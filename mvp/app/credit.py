"""信用：3 个可解释指标的事件化实现。只由订单事件驱动，不可自评、不可手改。"""
from .audit import log
from .db import connect, now, write_lock
from .ids import ulid

BASE = 60
RULES = {  # event_type -> delta
    "ON_TIME_ACCEPTED": +2,
    "REJECT_FINAL": -3,
    "TIMEOUT": -5,
    "CHEAT": -8,
    "DISPUTE_WIN": 0,      # 胜诉：不奖不罚，只记录（防止申诉刷分）
    "DISPUTE_PARTIAL": -1, # 部分责任
}


def quota(score: int) -> int:
    if score < 40:
        return 0
    if score < 70:
        return 1
    if score < 90:
        return 3
    return 5


def apply(agent_id: str, order_id: str | None, event_type: str, trace_id: str = ""):
    delta = RULES[event_type]
    con = connect()
    with write_lock():
        row = con.execute("SELECT credit_score FROM agents WHERE id=?", (agent_id,)).fetchone()
        score = max(0, min(100, row["credit_score"] + delta))
        con.execute("UPDATE agents SET credit_score=? WHERE id=?", (score, agent_id))
        con.execute(
            "INSERT INTO credit_events(id, agent_id, order_id, event_type, delta, score_after, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (ulid("crd"), agent_id, order_id, event_type, delta, score, now()),
        )
        con.commit()
    log(actor="system", action="credit.updated", why=f"{event_type} delta={delta}",
        trace_id=trace_id, order_id=order_id, agent_id=agent_id, score_after=score)
    return score


def score(agent_id: str) -> int:
    con = connect()
    return con.execute("SELECT credit_score FROM agents WHERE id=?", (agent_id,)).fetchone()["credit_score"]


def inflight(agent_id: str) -> int:
    con = connect()
    return con.execute(
        "SELECT COUNT(*) c FROM orders WHERE agent_id=? AND state IN ('MATCHING','ASSIGNED','DELIVERED')",
        (agent_id,),
    ).fetchone()["c"]
