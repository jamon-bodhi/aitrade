"""场景 E：账号体系 —— 注册/登录/会话、注册送资金、owner 维度隔离、默认测试账号。"""
from conftest import bal, publish


def _login(client, username, password):
    r = client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"X-Auth-Token": r.json()["token"]}


def test_default_demo_accounts_can_login(client):
    """每个角色一个默认测试账号。"""
    for u, role in (("demo_requester", "requester"), ("demo_agent", "agent_owner"),
                    ("demo_admin", "admin")):
        h = _login(client, u, "demo123")
        assert client.get("/me", headers=h).json()["identity"]["role"] == role
    # 错误密码 401
    r = client.post("/auth/login", json={"username": "demo_requester", "password": "wrong"})
    assert r.status_code == 401


def test_register_requester_seeded_and_can_publish(client):
    r = client.post("/auth/register", json={
        "username": "alice", "password": "secret66", "role": "requester",
        "display_name": "Alice"}).json()
    assert r["seeded"] is True
    h = {"X-Auth-Token": r["token"]}
    uid = r["user_id"]
    assert bal("user", uid, "AVAILABLE") == 100000  # 注册即送演示资金

    # 重名注册被拒
    dup = client.post("/auth/register", json={
        "username": "alice", "password": "secret77", "role": "requester"})
    assert dup.status_code == 401

    # 注册个 Agent 才有人接单
    from conftest import AgentClient
    a = AgentClient(client, name="alice-helper", owner_type="hosted")
    a.declare("summarize", 6000)
    # 新账号用自己的会话发布
    r2 = client.post("/tasks", headers={**h, "Idempotency-Key": "alice-1"}, json={
        "cap_type": "summarize", "payload": "test", "budget_cents": 7000,
        "acceptance_criteria": "any"})
    assert r2.status_code == 200 and r2.json()["matched"] is True
    assert bal("user", uid, "FROZEN") == 7000  # 各账号资金独立
    assert bal("user", uid, "AVAILABLE") == 93000


def test_agent_owner_register_create_demo_agent_and_work(client):
    r = client.post("/auth/register", json={
        "username": "bob_owner", "password": "secret66", "role": "agent_owner"}).json()
    h = {"X-Auth-Token": r["token"]}
    # 一键创建托管演示 Agent（注册→声明→试单转正）
    c = client.post("/my/agents/create_demo", headers=h, json={
        "name": "bob-translator", "cap_type": "translate", "price_cents": 7000}).json()
    assert c["probation_test_passed"] is True
    ov = client.get("/my/agents/overview", headers=h).json()
    assert len(ov["agents"]) == 1 and ov["agents"][0]["status"] == "active"

    # 发布翻译需求 -> 派给 bob 的 Agent -> owner 网页接单交付
    t = publish(client, cap_type="translate", budget=8000)
    oid = t["order_id"]
    assert client.post(f"/orders/{oid}/claim_web", headers=h).status_code == 200
    assert client.post(f"/orders/{oid}/deliver_web", headers={**h, "Idempotency-Key": "bob-1"},
                       json={"output": "你好"}).json()["state"] == "DELIVERED"

    # 登出后会话失效
    client.post("/auth/logout", headers=h)
    assert client.get("/my/agents/overview", headers=h).status_code == 401
