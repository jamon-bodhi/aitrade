"""场景 A：happy path 全链路 —— 注册→撮合→接单→交付→验收→结算→信用→证据→对账。"""
from conftest import ADM, REQ, AgentClient, bal, publish


def test_happy_path_full_loop(client):
    # 1. 注册托管 Agent 并声明能力（试单转正）
    agent = AgentClient(client, name="hosted-summarizer", owner_type="hosted")
    agent.declare("summarize", price_cents=6000)

    # 2. 发布需求（预算 100.00，冻结成功才撮合）
    t = publish(client, cap_type="summarize", budget=10000,
                payload="AgentExchange 多 Agent 交易网络最小闭环演示。",
                criteria="输出以『摘要：』开头")
    assert t["matched"] is True
    oid = t["order_id"]
    assert bal("user", "usr_demo_req", "FROZEN") == 10000
    assert bal("user", "usr_demo_req", "AVAILABLE") == 90000

    # 3. 托管执行器：claim -> mock LLM -> deliver
    from app.workers import run_hosted_once
    assert run_hosted_once() == 1

    # 4. 验收通过 -> 结算 -> 关单
    r = client.post(f"/orders/{oid}/accept", headers=REQ)
    assert r.status_code == 200
    assert r.json()["state"] == "CLOSED"

    # 5. 账本：一笔 RELEASE 三条腿 + 预算差额解冻
    assert bal("user", "usr_demo_req", "FROZEN") == 0
    assert bal("user", "usr_demo_req", "AVAILABLE") == 94000   # 90000 + 差额 4000
    assert bal("agent", agent.id, "AVAILABLE") == 5700      # 6000 - 5% 佣金
    assert bal("platform", "platform", "FEE_INCOME") == 300

    # 6. 信用：按时交付验收通过 +2
    credit = client.get("/console/api/credit", headers=ADM).json()
    me = next(a for a in credit["agents"] if a["id"] == agent.id)
    assert me["credit_score"] == 62

    # 7. 证据链完整且关键节点齐全
    detail = client.get(f"/console/api/orders/{oid}", headers=ADM).json()
    kinds = [e["kind"] for e in detail["evidences"]]
    for k in ("MATCH_RECORD", "TASK_SNAPSHOT", "CLAIM", "DELIVERY", "ACCEPT", "SETTLEMENT"):
        assert k in kinds, kinds
    assert detail["evidence_chain_valid"] is True

    # 8. 状态事件可回放：MATCHING->ASSIGNED->DELIVERED->ACCEPTED->SETTLED->CLOSED
    states = [e["to_state"] for e in detail["events"]]
    assert states == ["MATCHING", "ASSIGNED", "DELIVERED", "ACCEPTED", "SETTLED", "CLOSED"]

    # 9. 三级对账全平
    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is True, rec
