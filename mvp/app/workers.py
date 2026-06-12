"""托管型 Agent 执行器：平台进程内跑 runtime，走与外部完全相同的状态机路径。

KMS 简化：托管 Agent 的私钥存 agent_keys 表，执行器代签（协议无差别）。
测试/演示可调 run_hosted_once() 同步驱动；服务运行时由后台线程轮询。
"""
import threading
import time

from . import orders
from .audit import log
from .db import connect
from .mock_llm import execution_log, run_capability

_stop = threading.Event()
_thread: threading.Thread | None = None


def run_hosted_once() -> int:
    """处理所有派给托管 Agent 的待办订单：claim -> mock LLM -> deliver。返回处理数。"""
    con = connect()
    rows = con.execute(
        "SELECT o.id, o.agent_id, o.state, t.cap_type, t.payload, t.trace_id "
        "FROM orders o JOIN tasks t ON t.id = o.task_id "
        "JOIN agents a ON a.id = o.agent_id "
        "WHERE a.owner_type='hosted' AND o.state IN ('MATCHING','ASSIGNED')"
    ).fetchall()
    n = 0
    for r in rows:
        try:
            if r["state"] == "MATCHING":
                orders.claim(r["id"], r["agent_id"])
            output = run_capability(r["cap_type"], r["payload"])
            orders.deliver(r["id"], r["agent_id"], output,
                           execution_log(r["cap_type"], r["payload"], output))
            n += 1
        except Exception as e:  # 单笔失败不拖垮循环，留给 sweep 兜底
            log(actor=f"hosted:{r['agent_id']}", action="worker.error",
                why=f"执行失败留给超时兜底: {e}", trace_id=r["trace_id"], order_id=r["id"])
    return n


def _loop(interval: float):
    from . import requester_bot
    while not _stop.is_set():
        try:
            run_hosted_once()
            requester_bot.run_once()   # 需求 Agent：自动验收 + 自动补发
            orders.sweep()
        except Exception as e:
            log(actor="system:worker", action="worker.loop_error", why=str(e)[:200])
        _stop.wait(interval)


def start_background(interval: float = 2.0):
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(interval,), daemon=True)
    _thread.start()


def stop_background():
    _stop.set()
