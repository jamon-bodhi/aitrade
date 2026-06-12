"""场景 D：角色化 Web —— 三种角色各看各的、各做各的，越权一律 401。"""
from conftest import ADM, REQ, AgentClient, publish


def _wt(token):
    return {"X-Auth-Token": token}


def test_me_resolves_three_roles(client):
    agent = AgentClient(client, name="web-agent", owner_type="external")
    assert client.get("/me", headers=REQ).json()["identity"]["role"] == "requester"
    assert client.get("/me", headers=ADM).json()["identity"]["role"] == "admin"
    me = client.get("/me", headers=_wt(agent.web_token)).json()["identity"]
    assert me["role"] == "agent_owner" and me["via_agent"] == agent.id
    assert client.get("/me", headers=_wt("bad-token")).status_code == 401


def test_role_scoping_unauthorized(client):
    agent = AgentClient(client, name="web-agent2", owner_type="external")
    # 审计接口：需求方/接单方 token 都进不去
    assert client.get("/console/api/ledger", headers=REQ).status_code == 401
    assert client.get("/console/api/logs", headers=_wt(agent.web_token)).status_code == 401
    assert client.post("/reconcile", headers=REQ).status_code == 401
    # 需求方接口：接单方 token 进不去
    assert client.get("/my/requester/overview", headers=_wt(agent.web_token)).status_code == 401
    # 接单方接口：需求方 token 进不去
    assert client.get("/my/agents/overview", headers=REQ).status_code == 401


def test_agent_cannot_touch_others_order(client):
    a = AgentClient(client, name="agent-A", owner_type="external")
    b = AgentClient(client, name="agent-B", owner_type="external")
    a.declare("translate", 8000)
    b.declare("summarize", 8000)
    t = publish(client, cap_type="translate", budget=8000)
    oid = t["order_id"]  # 派给 A
    # B 的凭证不能接 A 的单
    r = client.post(f"/orders/{oid}/claim_web", headers=_wt(b.web_token))
    assert r.status_code == 401
    # A 自己可以
    assert client.post(f"/orders/{oid}/claim_web", headers=_wt(a.web_token)).status_code == 200


def test_full_loop_via_web_roles(client):
    """纯网页通道闭环：发布→接单→交付→拒收→申诉→裁决，全程三个角色各自的凭证。"""
    a = AgentClient(client, name="web-worker", owner_type="external")
    a.declare("translate", 8000)
    t = publish(client, cap_type="translate", budget=9000, payload="hello world")
    oid = t["order_id"]

    wt = _wt(a.web_token)
    assert client.post(f"/orders/{oid}/claim_web", headers=wt).json()["state"] == "ASSIGNED"
    assert client.post(f"/orders/{oid}/deliver_web", headers={**wt, "Idempotency-Key": "wdl-1"},
                       json={"output": "你好 世界"}).json()["state"] == "DELIVERED"

    # 需求方在自己的 overview 里能看到交付物
    ov = client.get("/my/requester/overview", headers=REQ).json()
    mine = next(o for tt in ov["tasks"] for o in tt["orders"] if o["id"] == oid)
    assert mine["delivery_output"] == "你好 世界"

    client.post(f"/orders/{oid}/reject", headers=REQ, json={"reason": "翻译不完整"})
    # 接单方 overview 能看到拒收理由，并从网页申诉
    aov = client.get("/my/agents/overview", headers=wt).json()
    rej = next(o for ag in aov["agents"] for o in ag["orders"] if o["id"] == oid)
    assert rej["reject_reason"] == "翻译不完整"
    d = client.post(f"/orders/{oid}/dispute_web", headers=wt,
                    json={"claim": "原文只有两个词，已全部翻译"}).json()

    # 审计在纠纷列表看到它并裁决
    lst = client.get("/console/api/disputes", headers=ADM).json()["disputes"]
    assert any(x["id"] == d["dispute_id"] and x["status"] == "OPEN" for x in lst)
    r = client.post(f"/disputes/{d['dispute_id']}/verdict", headers=ADM,
                    json={"agent_ratio": 1.0, "verdict": "拒收理由不成立，驳回"})
    assert r.json()["state"] == "CLOSED"

    from conftest import bal
    assert bal("agent", a.id, "AVAILABLE") == 7600
    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is True, rec
