"""结构化日志：每条必须回答 who / action / why，并挂 trace_id。日志解释"为什么发生"。"""
import json

from .db import connect, now, write_lock
from .ids import ulid


def log(actor: str, action: str, why: str, trace_id: str = "", order_id: str | None = None, **detail):
    con = connect()
    with write_lock():
        con.execute(
            "INSERT INTO logs(id, trace_id, order_id, actor, action, why, detail, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (ulid("log"), trace_id, order_id, actor, action, why,
             json.dumps(detail, ensure_ascii=False), now()),
        )
        con.commit()
