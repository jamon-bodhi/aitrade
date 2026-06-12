"""证据链：每单按时间 hash 链（content_hash = sha256(content)，prev_hash 指向上一条）。"""
import hashlib
import json

from .db import connect, now, write_lock
from .ids import ulid


def archive(order_id: str, kind: str, content: dict) -> str:
    body = json.dumps(content, ensure_ascii=False, sort_keys=True)
    h = hashlib.sha256(body.encode()).hexdigest()
    con = connect()
    with write_lock():
        prev = con.execute(
            "SELECT content_hash FROM evidences WHERE order_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        prev_hash = prev["content_hash"] if prev else ""
        eid = ulid("evd")
        con.execute(
            "INSERT INTO evidences(id, order_id, kind, content, content_hash, prev_hash, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (eid, order_id, kind, body, h, prev_hash, now()),
        )
        con.commit()
        return eid


def verify_chain(order_id: str) -> bool:
    """链校验：内容 hash 与 prev 指针都对得上。"""
    con = connect()
    rows = con.execute(
        "SELECT * FROM evidences WHERE order_id=? ORDER BY created_at, id", (order_id,)
    ).fetchall()
    prev = ""
    for r in rows:
        if hashlib.sha256(r["content"].encode()).hexdigest() != r["content_hash"]:
            return False
        if r["prev_hash"] != prev:
            return False
        prev = r["content_hash"]
    return True
