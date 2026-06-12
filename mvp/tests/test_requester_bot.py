"""场景 F：需求方 Agent —— 双 Agent 自动撮合成交（自动发单/自动验收/自动拒收）+ 当事人全链路。"""
from app.requester_bot import run_once
from app.workers import run_hosted_once
from conftest import ADM, REQ, AgentClient, bal, publish


def _bot(client, must_contain, payload="hello world", budget=8000, name="测试需求机"):
    r = client.post("/my/requester/bots", headers=REQ, json={
        "name": name, "cap_type": "translate", "payload": payload,
        "budget_cents": budget, "must_contain": must_contain, "cooldown_s": 10})
    assert r.status_code == 200, r.text
    return r.json()["bot_id"]


def test_two_agents_auto_trade_accept(client):
    """需求 Agent 自动发单 -> 托管接单 Agent 自动交付 -> 需求 Agent 自动验收 -> 自动结算。"""
    worker = AgentClient(client, name="auto-translator", owner_type="hosted")
    worker.declare("translate", price_cents=8000)
    bid = _bot(client, must_contain="你好")   # mock 翻译会把 hello -> 你好，规则可满足

    assert run_once()["auto_publish"] == 1    # ① 需求 Agent 自动发单
    assert run_hosted_once() == 1             # ② 接单 Agent 自动 claim + 把输入转成输出交付
    acted = run_once()                        # ③ 需求 Agent 自动验收
    assert acted["auto_accept"] == 1

    # 全自动结算完成：钱与状态都对
    assert bal("agent", worker.id, "AVAILABLE") == 7600
    assert bal("user", "usr_demo_req", "FROZEN") == 0
    ov = client.get("/my/requester/overview", headers=REQ).json()
    task = next(t for t in ov["tasks"] if t["bot_id"] == bid)
    assert task["status"] == "DONE"
    assert task["orders"][0]["state"] == "CLOSED"

    # 事件链里能看到自动验收的痕迹（actor 是 bot）
    j = client.get(f"/orders/{task['orders'][0]['id']}/journey", headers=REQ).json()
    actors = " ".join(e["actor"] for e in j["events"])
    assert f"bot:{bid}" in actors
    rec = client.post("/reconcile", headers=ADM).json()["result"]
    assert rec["all_pass"] is True, rec


def test_bot_auto_reject_when_rule_unmet(client):
    """交付物不满足必含关键词 -> 需求 Agent 自动拒收（接单方仍可申诉）。"""
    worker = AgentClient(client, name="auto-translator2", owner_type="hosted")
    worker.declare("translate", price_cents=8000)
    bid = _bot(client, must_contain="不可能出现的词XYZ")

    assert run_once()["auto_publish"] == 1
    assert run_hosted_once() == 1
    assert run_once()["auto_reject"] == 1

    ov = client.get("/my/requester/overview", headers=REQ).json()
    task = next(t for t in ov["tasks"] if t["bot_id"] == bid)
    assert task["orders"][0]["state"] == "REJECTED"

    # 冷却 + 在途限制：拒收未完结（OPEN），bot 不会立刻再发
    assert run_once()["auto_publish"] == 0


def test_bot_cooldown_and_manual_publish_guard(client):
    AgentClient(client, name="auto-t3", owner_type="hosted").declare("translate", 8000)
    bid = _bot(client, must_contain="你好")
    assert client.post(f"/my/requester/bots/{bid}/publish_once", headers=REQ).json()["published"]
    # 在途未完结时手动发单被拒
    r = client.post(f"/my/requester/bots/{bid}/publish_once", headers=REQ)
    assert r.status_code == 409
    # 暂停后自动循环不发单
    client.post(f"/my/requester/bots/{bid}/toggle", headers=REQ)
    run_hosted_once(); run_once()             # 完结在途单
    assert run_once()["auto_publish"] == 0    # paused 不补发


def test_journey_party_scope(client):
    """全链路视图只对当事人开放：需求方/该单 Agent 的 owner 可见，无关 Agent 401。"""
    a = AgentClient(client, name="party-a", owner_type="external")
    b = AgentClient(client, name="stranger-b", owner_type="external")
    a.declare("translate", 8000)
    b.declare("summarize", 8000)
    t = publish(client, cap_type="translate", budget=8000)
    oid = t["order_id"]
    a.signed("POST", f"/orders/{oid}/claim", {})

    assert client.get(f"/orders/{oid}/journey", headers=REQ).status_code == 200          # 需求方
    assert client.get(f"/orders/{oid}/journey",
                      headers={"X-Auth-Token": a.web_token}).status_code == 200          # 当事 Agent owner
    assert client.get(f"/orders/{oid}/journey", headers=ADM).status_code == 200          # 审计
    assert client.get(f"/orders/{oid}/journey",
                      headers={"X-Auth-Token": b.web_token}).status_code == 401          # 无关 Agent
