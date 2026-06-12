"""订单状态机：唯一事实源。账本、信用、证据全部由这里的状态转移驱动，禁止旁路。

状态图与触发者见《第一题架构方案》§6；每个非终态都有时钟兜底（sweep）。
"""
import hashlib
import json
import os

from . import credit, matching
from .audit import log
from .db import connect, now, write_lock
from .evidence import archive
from .ids import ulid
from .ledger import balance, post_journal
from .security import REQUESTER_ID

FEE_RATE = 0.05
CLAIM_TIMEOUT_S = int(os.environ.get("CLAIM_TIMEOUT_S", "900"))
ACCEPT_TIMEOUT_S = int(os.environ.get("ACCEPT_TIMEOUT_S", str(48 * 3600)))
APPEAL_TIMEOUT_S = int(os.environ.get("APPEAL_TIMEOUT_S", str(24 * 3600)))
MAX_ROUNDS = 3

# (from, to) -> 允许的触发角色
ALLOWED = {
    ("MATCHING", "ASSIGNED"): {"agent"},
    ("MATCHING", "EXPIRED"): {"system"},
    ("ASSIGNED", "DELIVERED"): {"agent"},
    ("ASSIGNED", "TIMEOUT"): {"system"},
    ("DELIVERED", "ACCEPTED"): {"requester", "system"},
    ("DELIVERED", "REJECTED"): {"requester"},
    ("REJECTED", "DISPUTED"): {"agent"},
    ("REJECTED", "REFUNDED"): {"system"},
    ("ACCEPTED", "SETTLED"): {"system"},
    ("DISPUTED", "SETTLED"): {"arbiter"},
    ("SETTLED", "CLOSED"): {"system"},
    ("REFUNDED", "CLOSED"): {"system"},
    ("EXPIRED", "CLOSED"): {"system"},
    ("TIMEOUT", "CLOSED"): {"system"},
}


class StateError(Exception):
    pass


def get_order(order_id: str) -> dict:
    row = connect().execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        raise StateError(f"order {order_id} not found")
    return dict(row)


def get_task(task_id: str) -> dict:
    row = connect().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise StateError(f"task {task_id} not found")
    return dict(row)


def transition(order_id: str, to_state: str, actor_role: str, actor_id: str,
               reason: str, trace_id: str, **deadline_updates) -> dict:
    """CAS 状态转移 + append-only 事件。非法转移/角色直接拒绝。"""
    con = connect()
    with write_lock():
        order = get_order(order_id)
        frm = order["state"]
        roles = ALLOWED.get((frm, to_state))
        if roles is None:
            raise StateError(f"illegal transition {frm} -> {to_state}")
        if actor_role not in roles:
            raise StateError(f"role {actor_role} cannot do {frm} -> {to_state}")
        sets = ", ".join(f"{k}=?" for k in deadline_updates)
        sql = f"UPDATE orders SET state=?, updated_at=?{', ' + sets if sets else ''} WHERE id=? AND state=?"
        params = [to_state, now(), *deadline_updates.values(), order_id, frm]
        cur = con.execute(sql, params)
        if cur.rowcount != 1:
            raise StateError(f"CAS failed: order {order_id} no longer in {frm}")
        con.execute(
            "INSERT INTO order_events(id, order_id, from_state, to_state, actor, reason, trace_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (ulid("oev"), order_id, frm, to_state, f"{actor_role}:{actor_id}", reason, trace_id, now()),
        )
    log(actor=f"{actor_role}:{actor_id}", action=f"order.{to_state.lower()}",
        why=reason, trace_id=trace_id, order_id=order_id, from_state=frm)
    order["state"] = to_state
    return order


def _close(order_id: str, trace_id: str):
    transition(order_id, "CLOSED", "system", "sweeper", "终态归档：信用+证据已沉淀", trace_id)


def _new_order(task: dict, winner: dict, round_: int, cands: list[dict]) -> str:
    con = connect()
    oid = ulid("ord")
    ts = now()
    with write_lock():
        con.execute(
            "INSERT INTO orders(id, task_id, agent_id, price_cents, state, round, claim_deadline, created_at, updated_at) "
            "VALUES (?,?,?,?, 'MATCHING', ?, ?, ?, ?)",
            (oid, task["id"], winner["agent_id"], winner["price_cents"], round_,
             ts + CLAIM_TIMEOUT_S, ts, ts),
        )
        con.execute(
            "INSERT INTO order_events(id, order_id, from_state, to_state, actor, reason, trace_id, created_at) "
            "VALUES (?,?,NULL,'MATCHING','system:matcher',?,?,?)",
            (ulid("oev"), oid,
             f"round {round_}: 派单给 {winner['agent_id']}（score={winner['score']}）", task["trace_id"], ts),
        )
    archive(oid, "MATCH_RECORD", {
        "round": round_, "winner": winner,
        "candidates": cands, "rule": "0.5*credit + 0.3*price + 0.2*load, 硬过滤见 matching.py",
    })
    return oid


def publish_task(*, cap_type: str, payload: str, budget_cents: int,
                 acceptance_criteria: str, requester_id: str = REQUESTER_ID,
                 bot_id: str | None = None) -> dict:
    """发布需求：冻结成功才进撮合（不冻结不撮合）。bot_id 标记由需求 Agent 自动发布。"""
    if not acceptance_criteria.strip():
        raise StateError("acceptance_criteria 必填：90% 的纠纷死于当初没说清楚")
    con = connect()
    tid = ulid("tsk")
    trace = ulid("trc")
    with write_lock():
        con.execute(
            "INSERT INTO tasks(id, requester_id, cap_type, payload, budget_cents, acceptance_criteria, status, trace_id, bot_id, created_at) "
            "VALUES (?,?,?,?,?,?, 'OPEN', ?, ?, ?)",
            (tid, requester_id, cap_type, payload, budget_cents, acceptance_criteria, trace, bot_id, now()),
        )
    # 冻结：需求方 AVAILABLE -> FROZEN（钱仍在其名下）
    post_journal(key=f"{tid}:FREEZE:1", biz_type="FREEZE", order_id=tid, actor=requester_id,
                 trace_id=trace, memo="发布需求冻结预算",
                 legs=[("user", requester_id, "AVAILABLE", -budget_cents),
                       ("user", requester_id, "FROZEN", +budget_cents)])
    log(actor=requester_id, action="task.published", why="预算冻结成功，进入撮合",
        trace_id=trace, task_id=tid, budget_cents=budget_cents)

    task = get_task(tid)
    winner, cands = matching.match(task)
    if winner is None:
        _refund_task(task, None, "无可派单候选（流拍）", trace)
        return {"task_id": tid, "order_id": None, "trace_id": trace, "matched": False}

    oid = _new_order(task, winner, 1, cands)
    archive(oid, "TASK_SNAPSHOT", {k: task[k] for k in
                                   ("id", "requester_id", "cap_type", "payload",
                                    "budget_cents", "acceptance_criteria")})
    return {"task_id": tid, "order_id": oid, "trace_id": trace,
            "matched": True, "agent_id": winner["agent_id"]}


def _refund_task(task: dict, order_id: str | None, reason: str, trace: str):
    """全额解冻归还。journal 挂订单（无订单时挂任务）。"""
    ref = order_id or task["id"]
    post_journal(key=f"{ref}:REFUND:1", biz_type="REFUND", order_id=ref,
                 actor="system", trace_id=trace, memo=reason,
                 legs=[("user", task["requester_id"], "FROZEN", -task["budget_cents"]),
                       ("user", task["requester_id"], "AVAILABLE", +task["budget_cents"])])
    con = connect()
    with write_lock():
        con.execute("UPDATE tasks SET status='REFUNDED' WHERE id=?", (task["id"],))
    log(actor="system", action="task.refunded", why=reason, trace_id=trace,
        task_id=task["id"], order_id=order_id)


def claim(order_id: str, agent_id: str) -> dict:
    order = get_order(order_id)
    if order["agent_id"] != agent_id:
        raise StateError("只能确认派给自己的订单")
    cap = connect().execute(
        "SELECT sla_seconds FROM capabilities WHERE agent_id=? AND cap_type="
        "(SELECT cap_type FROM tasks WHERE id=?)",
        (agent_id, order["task_id"]),
    ).fetchone()
    task = get_task(order["task_id"])
    order = transition(order_id, "ASSIGNED", "agent", agent_id,
                       "Agent 确认接单，SLA 计时开始", task["trace_id"],
                       sla_deadline=now() + (cap["sla_seconds"] if cap else 600))
    archive(order_id, "CLAIM", {"agent_id": agent_id, "at": now(), "sla_seconds": cap["sla_seconds"] if cap else 600})
    return order


def deliver(order_id: str, agent_id: str, output: str, execution_log: list | None = None) -> dict:
    order = get_order(order_id)
    if order["agent_id"] != agent_id:
        raise StateError("只能交付自己的订单")
    task = get_task(order["task_id"])
    order = transition(order_id, "DELIVERED", "agent", agent_id,
                       "交付物已提交，等待验收（48h 不验收自动通过）", task["trace_id"],
                       accept_deadline=now() + ACCEPT_TIMEOUT_S)
    archive(order_id, "DELIVERY", {
        "output": output,
        "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
        "execution_log": execution_log or [],
        "delivered_at": now(),
    })
    return order


def _settle_release(order: dict, trace: str):
    """验收通过：一笔 journal 三条腿。"""
    price = order["price_cents"]
    task = get_task(order["task_id"])
    fee = round(price * FEE_RATE)
    post_journal(key=f"{order['id']}:RELEASE:1", biz_type="RELEASE", order_id=order["id"],
                 actor="system", trace_id=trace, memo="验收通过结算",
                 legs=[("user", task["requester_id"], "FROZEN", -price),
                       ("agent", order["agent_id"], "AVAILABLE", +(price - fee)),
                       ("platform", "platform", "FEE_INCOME", +fee)])
    # 预算 > 报价的差额解冻归还
    diff = task["budget_cents"] - price
    if diff > 0:
        post_journal(key=f"{order['id']}:REFUND_DIFF:1", biz_type="REFUND", order_id=order["id"],
                     actor="system", trace_id=trace, memo="预算与报价差额解冻",
                     legs=[("user", task["requester_id"], "FROZEN", -diff),
                           ("user", task["requester_id"], "AVAILABLE", +diff)])
    con = connect()
    with write_lock():
        con.execute("UPDATE tasks SET status='DONE' WHERE id=?", (task["id"],))
    archive(order["id"], "SETTLEMENT", {"journal_key": f"{order['id']}:RELEASE:1",
                                        "price_cents": price, "fee_cents": fee,
                                        "agent_got_cents": price - fee})


def accept(order_id: str, actor_role: str = "requester", actor_id: str = REQUESTER_ID) -> dict:
    task = get_task(get_order(order_id)["task_id"])
    trace = task["trace_id"]
    order = transition(order_id, "ACCEPTED", actor_role, actor_id,
                       "需求方验收通过" if actor_role == "requester" else "48h 未验收，自动通过（防压单）",
                       trace)
    archive(order_id, "ACCEPT", {"by": f"{actor_role}:{actor_id}", "at": now()})
    order = transition(order_id, "SETTLED", "system", "settlement",
                       "结算：FROZEN -> Agent AVAILABLE + 平台佣金", trace)
    _settle_release(order, trace)
    credit.apply(order["agent_id"], order_id, "ON_TIME_ACCEPTED", trace)
    _close(order_id, trace)
    return get_order(order_id)


def reject(order_id: str, reason: str, actor_id: str = REQUESTER_ID) -> dict:
    if not reason.strip():
        raise StateError("拒收必须给理由（进证据链）")
    task = get_task(get_order(order_id)["task_id"])
    order = transition(order_id, "REJECTED", "requester", actor_id,
                       f"拒收：{reason}（Agent 可在 24h 内申诉）", task["trace_id"],
                       appeal_deadline=now() + APPEAL_TIMEOUT_S)
    archive(order_id, "REJECT", {"reason": reason, "by": actor_id, "at": now()})
    return order


def open_dispute(order_id: str, agent_id: str, claim_text: str) -> str:
    order = get_order(order_id)
    if order["agent_id"] != agent_id:
        raise StateError("只能就自己的订单申诉")
    task = get_task(order["task_id"])
    transition(order_id, "DISPUTED", "agent", agent_id, f"Agent 申诉：{claim_text}", task["trace_id"])
    con = connect()
    did = ulid("dsp")
    with write_lock():
        con.execute(
            "INSERT INTO disputes(id, order_id, opener, claim, status, created_at) "
            "VALUES (?,?,?,?, 'OPEN', ?)",
            (did, order_id, agent_id, claim_text, now()),
        )
    archive(order_id, "DISPUTE_OPEN", {"dispute_id": did, "claim": claim_text})
    # AI 辅助：自动打包证据链生成争议摘要（仅辅助，不裁决）
    reject_ev = connect().execute(
        "SELECT content FROM evidences WHERE order_id=? AND kind='REJECT' ORDER BY created_at DESC LIMIT 1",
        (order_id,),
    ).fetchone()
    reject_reason = json.loads(reject_ev["content"])["reason"] if reject_ev else "(未找到拒收理由)"
    archive(order_id, "DISPUTE_BRIEF", {
        "generated_by": "AI(mock) — 仅辅助仲裁，不做裁决",
        "requester_claim": reject_reason,
        "agent_claim": claim_text,
        "evidence_index": [r["kind"] for r in connect().execute(
            "SELECT kind FROM evidences WHERE order_id=? ORDER BY created_at", (order_id,)).fetchall()],
        "acceptance_criteria": task["acceptance_criteria"],
    })
    return did


def verdict(dispute_id: str, arbiter_id: str, agent_ratio: float, verdict_text: str) -> dict:
    """治理方裁决：按比例分账。ratio=1 驳回拒收全额结算；0 拒收成立全额退款。"""
    if not 0 <= agent_ratio <= 1:
        raise StateError("agent_ratio must be in [0,1]")
    con = connect()
    d = con.execute("SELECT * FROM disputes WHERE id=?", (dispute_id,)).fetchone()
    if not d or d["status"] != "OPEN":
        raise StateError("dispute not open")
    order = get_order(d["order_id"])
    task = get_task(order["task_id"])
    trace = task["trace_id"]
    price = order["price_cents"]

    transition(order["id"], "SETTLED", "arbiter", arbiter_id,
               f"裁决：agent_ratio={agent_ratio}（{verdict_text}）", trace)

    agent_gross = round(price * agent_ratio)
    fee = round(agent_gross * FEE_RATE)
    refund = task["budget_cents"] - agent_gross
    legs = [("user", task["requester_id"], "FROZEN", -task["budget_cents"])]
    if agent_gross - fee > 0:
        legs.append(("agent", order["agent_id"], "AVAILABLE", +(agent_gross - fee)))
    if fee > 0:
        legs.append(("platform", "platform", "FEE_INCOME", +fee))
    if refund > 0:
        legs.append(("user", task["requester_id"], "AVAILABLE", +refund))
    biz = "RELEASE" if agent_ratio == 1 else ("REFUND" if agent_ratio == 0 else "SPLIT")
    post_journal(key=f"{order['id']}:{biz}:1", biz_type=biz, order_id=order["id"],
                 actor=f"arbiter:{arbiter_id}", trace_id=trace,
                 memo=f"裁决分账 ratio={agent_ratio}", legs=legs)

    with write_lock():
        con.execute("UPDATE disputes SET status='RESOLVED', verdict=?, agent_ratio=?, arbiter=?, resolved_at=? "
                    "WHERE id=?", (verdict_text, agent_ratio, arbiter_id, now(), dispute_id))
        con.execute("UPDATE tasks SET status=? WHERE id=?",
                    ("DONE" if agent_ratio > 0 else "REFUNDED", task["id"]))
    archive(order["id"], "VERDICT", {"dispute_id": dispute_id, "arbiter": arbiter_id,
                                     "agent_ratio": agent_ratio, "verdict": verdict_text,
                                     "journal_key": f"{order['id']}:{biz}:1"})
    if agent_ratio >= 1:
        credit.apply(order["agent_id"], order["id"], "DISPUTE_WIN", trace)
    elif agent_ratio <= 0:
        credit.apply(order["agent_id"], order["id"], "REJECT_FINAL", trace)
    else:
        credit.apply(order["agent_id"], order["id"], "DISPUTE_PARTIAL", trace)
    _close(order["id"], trace)
    return get_order(order["id"])


def sweep(now_ts: int | None = None) -> dict:
    """时钟兜底：状态机不允许卡死，钱永远有去处。可手动触发（测试/演示）。"""
    ts = now_ts or now()
    con = connect()
    acted = {"claim_timeout": 0, "sla_timeout": 0, "auto_accept": 0, "appeal_expired": 0}

    # 1) 派单未接 -> 顺延候选 / 流拍退款
    for o in con.execute("SELECT id FROM orders WHERE state='MATCHING' AND claim_deadline < ?", (ts,)).fetchall():
        order = get_order(o["id"])
        task = get_task(order["task_id"])
        transition(order["id"], "EXPIRED", "system", "sweeper",
                   f"⏰ {CLAIM_TIMEOUT_S}s 未确认接单", task["trace_id"])
        _close(order["id"], task["trace_id"])
        tried = {r["agent_id"] for r in con.execute(
            "SELECT agent_id FROM orders WHERE task_id=?", (task["id"],)).fetchall()}
        if order["round"] < MAX_ROUNDS:
            winner, cands = matching.match(task, exclude_agents=tried)
            if winner:
                _new_order(task, winner, order["round"] + 1, cands)
                acted["claim_timeout"] += 1
                continue
        _refund_task(task, order["id"], "派单 3 轮无人接 / 无候选，流拍退款", task["trace_id"])
        acted["claim_timeout"] += 1

    # 2) 超 SLA 未交付 -> TIMEOUT + 退款 + 扣信用
    for o in con.execute("SELECT id FROM orders WHERE state='ASSIGNED' AND sla_deadline < ?", (ts,)).fetchall():
        order = get_order(o["id"])
        task = get_task(order["task_id"])
        transition(order["id"], "TIMEOUT", "system", "sweeper", "⏰ 超 SLA 未交付", task["trace_id"])
        _refund_task(task, order["id"], "超时退款", task["trace_id"])
        credit.apply(order["agent_id"], order["id"], "TIMEOUT", task["trace_id"])
        _close(order["id"], task["trace_id"])
        acted["sla_timeout"] += 1

    # 3) 超时未验收 -> 自动通过（防压单占资金）
    for o in con.execute("SELECT id FROM orders WHERE state='DELIVERED' AND accept_deadline < ?", (ts,)).fetchall():
        accept(o["id"], actor_role="system", actor_id="sweeper")
        acted["auto_accept"] += 1

    # 4) 拒收后未申诉 -> 退款 + 扣信用
    for o in con.execute("SELECT id FROM orders WHERE state='REJECTED' AND appeal_deadline < ?", (ts,)).fetchall():
        order = get_order(o["id"])
        task = get_task(order["task_id"])
        transition(order["id"], "REFUNDED", "system", "sweeper",
                   "⏰ 24h 未申诉，拒收生效退款", task["trace_id"])
        _refund_task(task, order["id"], "拒收成立退款", task["trace_id"])
        credit.apply(order["agent_id"], order["id"], "REJECT_FINAL", task["trace_id"])
        _close(order["id"], task["trace_id"])
        acted["appeal_expired"] += 1

    if any(acted.values()):
        log(actor="system:sweeper", action="sweep.done", why="时钟兜底扫描", **acted)
    return acted


