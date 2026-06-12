"""场景 B：拒收与纠纷 —— 外部 Agent 签名协议全程 + 部分责任裁决分账 + 未申诉自动退款。"""
from app.db import now
from conftest import ADM, REQ, AgentClient, bal, publish


def test_reject_then_partial_verdict(client):
    agent = AgentClient(client, name="ext-translator", owner_type="external")
    agent.declare("translate", price_cents=8000)

    t = publish(client, cap_type="translate", budget=9000, payload="hello agent world")
    oid = t["order_id"]

    # 外部 Agent：poll -> claim -> deliver（全程 Ed25519 签名）
    polled = agent.signed("GET", f"/agents/{agent.id}/tasks/poll").json()
    assert any(o["order_id"] == oid for o in polled["orders"])
    assert agent.signed("POST", f"/orders/{oid}/claim", {}).status_code == 200
    assert agent.signed("POST", f"/orders/{oid}/deliver",
                        {"output": "你好 智能体 世界", "execution_log": []}).status_code == 200

    # 拒收必须给理由
    r = client.post(f"/orders/{oid}/reject", headers=REQ, json={"reason": ""})
    assert r.status_code == 409
    r = client.post(f"/orders/{oid}/reject", headers=REQ,
                    json={"reason": "Agent 不应译为智能体"})
    assert r.json()["state"] == "REJECTED"

    # 申诉 -> 裁决：部分责任 ratio=0.4
    d = agent.signed("POST", f"/orders/{oid}/dispute",
                     {"claim": "验收标准未定义专有名词清单"}).json()
    r = client.post(f"/disputes/{d['dispute_id']}/verdict", headers=ADM,
                    json={"agent_ratio": 0.4, "verdict": "标准有歧义，部分责任"})
    assert r.json()["state"] == "CLOSED"

    # 分账：price=8000, agent_gross=3200, fee=160 -> agent +3040, 需求方退 5800
    assert bal("agent", agent.id, "AVAILABLE") == 3040
    assert bal("platform", "platform", "FEE_INCOME") == 160
    assert bal("user", "usr_demo_req", "AVAILABLE") == 96800
    assert bal("user", "usr_demo_req", "FROZEN") == 0

    # 信用：部分责任 -1 -> 59
    credit = client.get("/console/api/credit", headers=ADM).json()
    me = next(a for a in credit["agents"] if a["id"] == agent.id)
    assert me["credit_score"] == 59

    # 证据链：REJECT / DISPUTE_OPEN / AI 摘要 / VERDICT 全在链上
    detail = client.get(f"/console/api/orders/{oid}", headers=ADM).json()
    kinds = [e["kind"] for e in detail["evidences"]]
    for k in ("REJECT", "DISPUTE_OPEN", "DISPUTE_BRIEF", "VERDICT"):
        assert k in kinds
    assert detail["evidence_chain_valid"] is True

    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is True, rec


def test_reject_no_appeal_auto_refund(client):
    agent = AgentClient(client, name="ext-2", owner_type="external")
    agent.declare("translate", price_cents=8000)
    t = publish(client, cap_type="translate", budget=8000)
    oid = t["order_id"]
    agent.signed("POST", f"/orders/{oid}/claim", {})
    agent.signed("POST", f"/orders/{oid}/deliver", {"output": "x", "execution_log": []})
    client.post(f"/orders/{oid}/reject", headers=REQ, json={"reason": "质量不合格"})

    # 时钟兜底：25h 后未申诉 -> 自动退款 + 扣信用
    r = client.post(f"/admin/sweep?at={now() + 25 * 3600}", headers=ADM)
    assert r.json()["acted"]["appeal_expired"] == 1
    assert bal("user", "usr_demo_req", "AVAILABLE") == 100000  # 全额回来
    assert bal("user", "usr_demo_req", "FROZEN") == 0
    credit = client.get("/console/api/credit", headers=ADM).json()
    me = next(a for a in credit["agents"] if a["id"] == agent.id)
    assert me["credit_score"] == 57  # 60 - 3

    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is True, rec
