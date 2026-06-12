"""场景 C：幂等与防重放 —— API 幂等键 / 账本幂等键 / nonce 重放 / 旁路改数被对账抓住。"""
from app.db import connect
from app.ledger import post_journal
from conftest import ADM, AgentClient, bal, publish


def test_api_idempotency_publish(client):
    AgentClient(client, name="h1", owner_type="hosted").declare("summarize", 6000)
    r1 = publish(client, cap_type="summarize", budget=7000, idem="task-key-1")
    r2 = publish(client, cap_type="summarize", budget=7000, idem="task-key-1")
    assert r1["task_id"] == r2["task_id"]          # 重放返回首次结果
    assert r2.get("idempotent_replay") is True
    n = connect().execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
    assert n == 1                                   # 只生效一次
    assert bal("user", "usr_demo_req", "FROZEN") == 7000  # 只冻结一次


def test_deliver_idempotent_replay(client):
    agent = AgentClient(client, name="e1", owner_type="external")
    agent.declare("translate", 8000)
    t = publish(client, cap_type="translate", budget=8000)
    oid = t["order_id"]
    agent.signed("POST", f"/orders/{oid}/claim", {})
    r1 = agent.signed("POST", f"/orders/{oid}/deliver",
                      {"output": "你好", "execution_log": []}, idem="deliver-1")
    r2 = agent.signed("POST", f"/orders/{oid}/deliver",
                      {"output": "你好", "execution_log": []}, idem="deliver-1")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r2.json().get("idempotent_replay") is True
    n = connect().execute(
        "SELECT COUNT(*) AS c FROM evidences WHERE order_id=? AND kind='DELIVERY'", (oid,)
    ).fetchone()["c"]
    assert n == 1                                   # 交付物只归档一次
    # 不带幂等键的二次交付：状态机直接拒绝
    r3 = agent.signed("POST", f"/orders/{oid}/deliver", {"output": "x", "execution_log": []})
    assert r3.status_code == 409


def test_ledger_journal_idempotency(client):
    r1 = post_journal(key="dup:TEST:1", biz_type="SEED", order_id=None, actor="t",
                      trace_id="t", legs=[("platform", "platform", "MINT", -100),
                                          ("user", "usr_demo_req", "AVAILABLE", +100)])
    before = bal("user", "usr_demo_req", "AVAILABLE")
    r2 = post_journal(key="dup:TEST:1", biz_type="SEED", order_id=None, actor="t",
                      trace_id="t", legs=[("platform", "platform", "MINT", -100),
                                          ("user", "usr_demo_req", "AVAILABLE", +100)])
    assert r2["duplicate"] is True and r1["journal_id"] == r2["journal_id"]
    assert bal("user", "usr_demo_req", "AVAILABLE") == before  # 余额没有第二次变化


def test_nonce_replay_rejected(client):
    agent = AgentClient(client, name="e2", owner_type="external")
    import time

    from app.security import new_nonce
    ts, nonce = str(int(time.time())), new_nonce()
    path = f"/agents/{agent.id}/tasks/poll"
    r1 = agent.signed("GET", path, ts=ts, nonce=nonce)
    assert r1.status_code == 200
    r2 = agent.signed("GET", path, ts=ts, nonce=nonce)  # 同 nonce 重放
    assert r2.status_code == 401
    assert "replay" in r2.json()["error"]


def test_tamper_is_caught_by_reconcile(client):
    """旁路改余额（违反不变量 2）必须被 L2 对账抓住。"""
    con = connect()
    con.execute("UPDATE accounts SET balance_cents = balance_cents + 12345 "
                "WHERE owner_id='usr_demo_req' AND kind='AVAILABLE'")
    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is False
    assert rec["L2_account_vs_postings"]["pass"] is False
