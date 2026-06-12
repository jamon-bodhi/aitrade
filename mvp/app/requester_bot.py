"""需求方 Agent（requester bot）：自动发单 + 按规则自动验收。

与接单 Agent 形成"两个 Agent 在平台自动撮合成交"的闭环：
- 发单：active 状态、名下无在途任务、过了冷却期 → 自动补发一单
- 验收：名下订单 DELIVERED 时按 must_contain 规则自动验收/拒收（理由自动写入证据链）
"""
import json

from . import orders
from .audit import log
from .db import connect, now, write_lock
from .ids import ulid
from .ledger import InsufficientFunds


class BotError(Exception):
    pass


def create_bot(requester_user_id: str, name: str, cap_type: str, payload: str,
               budget_cents: int, must_contain: str, cooldown_s: int = 60) -> str:
    if not must_contain.strip():
        raise BotError("自动验收规则（必含关键词）不能为空")
    con = connect()
    bid = ulid("bot")
    with write_lock():
        con.execute(
            "INSERT INTO requester_bots(id, requester_user_id, name, cap_type, payload, "
            "budget_cents, must_contain, status, cooldown_s, last_publish_at, created_at) "
            "VALUES (?,?,?,?,?,?,?, 'active', ?, 0, ?)",
            (bid, requester_user_id, name, cap_type, payload, budget_cents,
             must_contain, cooldown_s, now()),
        )
    log(actor=f"bot:{bid}", action="bot.created",
        why=f"需求 Agent 创建：自动发布 {cap_type} 需求并按「{must_contain}」自动验收")
    return bid


def get_bot(bot_id: str, requester_user_id: str | None = None) -> dict:
    row = connect().execute("SELECT * FROM requester_bots WHERE id=?", (bot_id,)).fetchone()
    if not row:
        raise BotError("需求 Agent 不存在")
    if requester_user_id and row["requester_user_id"] != requester_user_id:
        raise BotError("不能操作别人的需求 Agent")
    return dict(row)


def set_status(bot_id: str, requester_user_id: str, status: str):
    get_bot(bot_id, requester_user_id)
    con = connect()
    with write_lock():
        con.execute("UPDATE requester_bots SET status=? WHERE id=?", (status, bot_id))
    log(actor=f"bot:{bot_id}", action="bot.status", why=f"需求 Agent 切换为 {status}")


def list_bots(requester_user_id: str) -> list[dict]:
    con = connect()
    bots = [dict(r) for r in con.execute(
        "SELECT * FROM requester_bots WHERE requester_user_id=? ORDER BY created_at",
        (requester_user_id,)).fetchall()]
    for b in bots:
        stats = con.execute(
            "SELECT status, COUNT(*) AS c FROM tasks WHERE bot_id=? GROUP BY status", (b["id"],)
        ).fetchall()
        b["task_stats"] = {r["status"]: r["c"] for r in stats}
        b["open_tasks"] = b["task_stats"].get("OPEN", 0)
    return bots


def _publish(bot: dict) -> dict | None:
    con = connect()
    with write_lock():
        con.execute("UPDATE requester_bots SET last_publish_at=? WHERE id=?", (now(), bot["id"]))
    try:
        result = orders.publish_task(
            cap_type=bot["cap_type"], payload=bot["payload"],
            budget_cents=bot["budget_cents"],
            acceptance_criteria=f"交付物必须包含「{bot['must_contain']}」（需求 Agent 自动验收）",
            requester_id=bot["requester_user_id"], bot_id=bot["id"])
        log(actor=f"bot:{bot['id']}", action="bot.published",
            why="需求 Agent 自动发单", trace_id=result["trace_id"], task_id=result["task_id"])
        return result
    except InsufficientFunds:
        log(actor=f"bot:{bot['id']}", action="bot.publish_skipped", why="余额不足，跳过本轮发单")
        return None


def publish_once(bot_id: str, requester_user_id: str) -> dict | None:
    """手动触发一单（不受冷却限制，但要求名下无在途任务，防止连点刷单）。"""
    bot = get_bot(bot_id, requester_user_id)
    open_cnt = connect().execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE bot_id=? AND status='OPEN'", (bot_id,)
    ).fetchone()["c"]
    if open_cnt > 0:
        raise BotError("已有在途任务，等它完结后再发")
    return _publish(bot)


def run_once() -> dict:
    """worker 周期调用：自动验收 + 自动补发。"""
    con = connect()
    acted = {"auto_accept": 0, "auto_reject": 0, "auto_publish": 0}

    # 1) 自动验收：bot 名下 DELIVERED 订单
    rows = con.execute(
        "SELECT o.id AS oid, b.id AS bid, b.must_contain "
        "FROM orders o JOIN tasks t ON t.id=o.task_id "
        "JOIN requester_bots b ON b.id=t.bot_id WHERE o.state='DELIVERED'"
    ).fetchall()
    for r in rows:
        ev = con.execute(
            "SELECT content FROM evidences WHERE order_id=? AND kind='DELIVERY' "
            "ORDER BY created_at DESC LIMIT 1", (r["oid"],)).fetchone()
        output = json.loads(ev["content"])["output"] if ev else ""
        try:
            if r["must_contain"] in output:
                orders.accept(r["oid"], actor_role="requester", actor_id=f"bot:{r['bid']}")
                log(actor=f"bot:{r['bid']}", action="bot.auto_accept",
                    why=f"自动验收通过：交付物包含「{r['must_contain']}」", order_id=r["oid"])
                acted["auto_accept"] += 1
            else:
                orders.reject(r["oid"],
                              f"需求 Agent 自动验收未通过：交付物未包含「{r['must_contain']}」",
                              actor_id=f"bot:{r['bid']}")
                acted["auto_reject"] += 1
        except orders.StateError:
            pass  # 状态已被并发处理，跳过

    # 2) 自动补发：active、无在途任务、过冷却
    for b in con.execute("SELECT * FROM requester_bots WHERE status='active'").fetchall():
        open_cnt = con.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE bot_id=? AND status='OPEN'", (b["id"],)
        ).fetchone()["c"]
        if open_cnt == 0 and now() - b["last_publish_at"] >= b["cooldown_s"]:
            if _publish(dict(b)):
                acted["auto_publish"] += 1
    return acted
