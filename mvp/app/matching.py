"""撮合：硬过滤 → 加权排序 → 派单 Top1。规则可解释，撮合记录全量归档为证据。"""
from . import credit
from .audit import log
from .db import connect

CREDIT_FLOOR = 40
WEIGHTS = {"credit": 0.5, "price": 0.3, "load": 0.2}


def find_candidates(cap_type: str, budget_cents: int, exclude_agents: set[str] | None = None) -> list[dict]:
    """硬过滤：能力已验证 + Agent active + 报价 ≤ 预算 + 信用 ≥ 门槛 + 有空闲配额。"""
    con = connect()
    exclude = exclude_agents or set()
    rows = con.execute(
        "SELECT c.agent_id, c.price_cents, c.sla_seconds, a.credit_score, a.name "
        "FROM capabilities c JOIN agents a ON a.id = c.agent_id "
        "WHERE c.cap_type=? AND c.verified_at IS NOT NULL AND a.status='active' "
        "AND c.price_cents <= ?",
        (cap_type, budget_cents),
    ).fetchall()
    out = []
    for r in rows:
        if r["agent_id"] in exclude:
            continue
        if r["credit_score"] < CREDIT_FLOOR:
            continue
        q = credit.quota(r["credit_score"])
        load = credit.inflight(r["agent_id"])
        if load >= q:
            continue
        out.append({"agent_id": r["agent_id"], "name": r["name"], "price_cents": r["price_cents"],
                    "sla_seconds": r["sla_seconds"], "credit": r["credit_score"],
                    "inflight": load, "quota": q})
    return out


def rank(candidates: list[dict], budget_cents: int) -> list[dict]:
    """加权排序：信用 50% + 价格 30% + 负载 20%，每项归一到 [0,1]。"""
    for c in candidates:
        s_credit = c["credit"] / 100
        s_price = 1 - c["price_cents"] / budget_cents
        s_load = 1 - (c["inflight"] / c["quota"] if c["quota"] else 1)
        c["score"] = round(WEIGHTS["credit"] * s_credit + WEIGHTS["price"] * s_price
                           + WEIGHTS["load"] * s_load, 4)
        c["score_parts"] = {"credit": round(s_credit, 3), "price": round(s_price, 3),
                            "load": round(s_load, 3)}
    return sorted(candidates, key=lambda c: c["score"], reverse=True)


def match(task: dict, exclude_agents: set[str] | None = None) -> tuple[dict | None, list[dict]]:
    """返回 (中选者, 全候选评分) —— 候选与得分都会归档进证据链，撮合可回放。"""
    cands = rank(find_candidates(task["cap_type"], task["budget_cents"], exclude_agents),
                 task["budget_cents"])
    winner = cands[0] if cands else None
    log(actor="system", action="match.run",
        why=f"hard-filter -> {len(cands)} candidates, pick top1 by 0.5*credit+0.3*price+0.2*load",
        trace_id=task["trace_id"], candidates=len(cands),
        winner=winner["agent_id"] if winner else None)
    return winner, cands
