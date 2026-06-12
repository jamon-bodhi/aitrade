"""FastAPI 入口：接口与《第一题架构方案》§11 一一对应，外加角色化 Web 视图 API。

鉴权三类：
- 接单 Agent 机器通道：Ed25519 签名（X-Agent-Id / X-Timestamp / X-Nonce / X-Signature）
- 网页角色（X-Auth-Token）：需求方 / 审计治理(admin) / Agent owner（注册返回的 web_token）
- 所有写接口支持 Idempotency-Key
"""
import json
import os

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import credit, orders, registry, requester_bot, workers
from .db import connect, now
from .evidence import verify_chain
from .ledger import balance, reconcile
from .ids import ulid
from .ledger import post_journal
from .security import (
    ADMIN_ID,
    AGENT_OWNER_ID,
    REQUESTER_ID,
    AuthError,
    api_idempotent,
    api_idempotent_store,
    create_user,
    gen_keypair,
    login as do_login,
    logout as do_logout,
    require_role,
    resolve_web_identity,
    verify_agent_request,
)

app = FastAPI(title="AgentExchange MVP", version="0.3.0")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "static")

DEMO_AGENTS = [  # 固定网页凭证，方便演示登录（README 注明 demo 级）
    ("demo-摘要官·托管", "hosted", "summarize", 6000, "demo-agent-hosted-1"),
    ("demo-翻译官·托管", "hosted", "translate", 9000, "demo-agent-hosted-2"),
    ("demo-翻译侠·外部", "external", "translate", 9500, "demo-agent-ext-1"),
]


DEMO_USERS = [  # 每个角色一个默认测试账号（页面登录框可一键填充）
    ("demo_requester", "demo123", "requester", "演示需求方", REQUESTER_ID),
    ("demo_agent", "demo123", "agent_owner", "演示接单方", AGENT_OWNER_ID),
    ("demo_admin", "demo123", "admin", "演示审计员", ADMIN_ID),
]


def _seed_requester_funds(user_id: str):
    """新需求方注册即送演示资金 1000.00（MINT 复式记账，幂等）。"""
    post_journal(key=f"seed:{user_id}:1", biz_type="SEED", order_id=None, actor="system",
                 trace_id="register", memo="注册赠送演示资金",
                 legs=[("platform", "platform", "MINT", -100000),
                       ("user", user_id, "AVAILABLE", +100000)])


def _bootstrap_users():
    con = connect()
    for username, pwd, role, disp, fixed_id in DEMO_USERS:
        if not con.execute("SELECT 1 FROM users WHERE id=?", (fixed_id,)).fetchone():
            create_user(username, pwd, role, disp, fixed_id=fixed_id)
    _seed_requester_funds(REQUESTER_ID)


def _bootstrap_demo_agents():
    con = connect()
    if con.execute("SELECT COUNT(*) AS c FROM agents").fetchone()["c"] > 0:
        return
    for name, otype, cap, price, token in DEMO_AGENTS:
        priv, pub = gen_keypair()
        r = registry.register_agent(name, otype, pub,
                                    privkey_managed=priv if otype == "hosted" else None,
                                    web_token=token, owner_user_id=AGENT_OWNER_ID)
        registry.declare_capability(r["agent_id"], cap, price, 600)
        registry.verify_capability(r["agent_id"], cap)


@app.on_event("startup")
def _startup():
    connect()
    _bootstrap_users()
    if os.environ.get("DISABLE_BOOTSTRAP") != "1":
        _bootstrap_demo_agents()
    if os.environ.get("DISABLE_WORKER") != "1":
        workers.start_background()


@app.exception_handler(orders.StateError)
def _state_err(_, exc):
    return JSONResponse(status_code=409, content={"code": 409, "error": str(exc)})


@app.exception_handler(requester_bot.BotError)
def _bot_err(_, exc):
    return JSONResponse(status_code=409, content={"code": 409, "error": str(exc)})


@app.exception_handler(AuthError)
def _auth_err(_, exc):
    return JSONResponse(status_code=401, content={"code": 401, "error": str(exc)})


async def _signed_agent(request: Request) -> dict:
    body = await request.body()
    try:
        return verify_agent_request(
            agent_id=request.headers.get("X-Agent-Id", ""),
            ts=request.headers.get("X-Timestamp", ""),
            nonce=request.headers.get("X-Nonce", ""),
            signature_b64=request.headers.get("X-Signature", ""),
            method=request.method,
            path=request.url.path,
            body=body,
        )
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"signature verification failed: {e}")


def _owner_can_act(token: str | None, order_id: str) -> tuple[dict, str]:
    """接单方（owner）操作校验：订单所属 Agent 必须归我所有（或我以该 Agent 的 web_token 进入）。
    返回 (身份, 该订单的 agent_id)。"""
    who = resolve_web_identity(token)
    if who["role"] != "agent_owner":
        raise AuthError("需要接单方账号")
    o = orders.get_order(order_id)
    agent = connect().execute("SELECT id, owner_user_id FROM agents WHERE id=?",
                              (o["agent_id"],)).fetchone()
    owned = agent["owner_user_id"] == who["id"]
    via = who.get("via_agent") == agent["id"]
    if not (owned or via):
        raise AuthError("不能操作不属于你的 Agent 的订单")
    return who, o["agent_id"]


# ---------- 账号：注册 / 登录 ----------

class RegisterUserIn(BaseModel):
    username: str
    password: str
    role: str = Field(pattern="^(requester|agent_owner)$")  # 审计账号不开放自助注册
    display_name: str = ""


@app.post("/auth/register")
def auth_register(body: RegisterUserIn):
    uid = create_user(body.username, body.password, body.role, body.display_name)
    if body.role == "requester":
        _seed_requester_funds(uid)   # 注册即送演示资金，方便上手
    sess = do_login(body.username, body.password)
    return {"code": 0, **sess, "seeded": body.role == "requester"}


class LoginIn(BaseModel):
    username: str
    password: str


@app.post("/auth/login")
def auth_login(body: LoginIn):
    return {"code": 0, **do_login(body.username, body.password)}


@app.post("/auth/logout")
def auth_logout(x_auth_token: str | None = Header(default=None)):
    if x_auth_token:
        do_logout(x_auth_token)
    return {"code": 0}


@app.get("/me")
def me(x_auth_token: str | None = Header(default=None)):
    return {"code": 0, "identity": resolve_web_identity(x_auth_token)}


# ---------- 注册与能力（机器通道） ----------

class RegisterIn(BaseModel):
    name: str
    owner_type: str = Field(pattern="^(hosted|external|user|internal)$")
    pubkey: str


@app.post("/agents")
def register(body: RegisterIn):
    r = registry.register_agent(body.name, body.owner_type, body.pubkey)
    return {"code": 0, **r, "status": "probation"}


class CapabilityIn(BaseModel):
    cap_type: str
    price_cents: int = Field(gt=0)
    sla_seconds: int = Field(gt=0)
    io_schema: str = "{}"


@app.post("/agents/{agent_id}/capabilities")
async def declare_capability(agent_id: str, body: CapabilityIn, request: Request):
    agent = await _signed_agent(request)
    if agent["id"] != agent_id:
        raise AuthError("签名身份与路径 agent_id 不一致")
    cid = registry.declare_capability(agent_id, body.cap_type, body.price_cents,
                                      body.sla_seconds, body.io_schema)
    passed = registry.verify_capability(agent_id, body.cap_type)
    return {"code": 0, "capability_id": cid, "probation_test_passed": passed}


# ---------- 需求方 ----------

class TaskIn(BaseModel):
    cap_type: str
    payload: str
    budget_cents: int = Field(gt=0)
    acceptance_criteria: str


@app.post("/tasks")
def publish_task(body: TaskIn,
                 x_auth_token: str | None = Header(default=None),
                 idempotency_key: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    cached = api_idempotent(idempotency_key)
    if cached:
        return JSONResponse(content={**json.loads(cached), "idempotent_replay": True})
    result = orders.publish_task(cap_type=body.cap_type, payload=body.payload,
                                 budget_cents=body.budget_cents,
                                 acceptance_criteria=body.acceptance_criteria,
                                 requester_id=requester)
    resp = {"code": 0, **result}
    api_idempotent_store(idempotency_key, json.dumps(resp))
    return resp


@app.get("/my/requester/overview")
def requester_overview(x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    con = connect()
    cap_types = [dict(r) for r in con.execute(
        "SELECT cap_type, MIN(price_cents) AS min_price, COUNT(*) AS providers "
        "FROM capabilities WHERE verified_at IS NOT NULL GROUP BY cap_type").fetchall()]
    tasks = [dict(r) for r in con.execute(
        "SELECT * FROM tasks WHERE requester_id=? ORDER BY created_at DESC LIMIT 30",
        (requester,)).fetchall()]
    for t in tasks:
        t["orders"] = [dict(o) for o in con.execute(
            "SELECT o.id, o.agent_id, a.name AS agent_name, o.price_cents, o.state, o.round, "
            "o.accept_deadline, o.appeal_deadline FROM orders o JOIN agents a ON a.id=o.agent_id "
            "WHERE o.task_id=? ORDER BY o.created_at", (t["id"],)).fetchall()]
        for o in t["orders"]:
            ev = con.execute(
                "SELECT content FROM evidences WHERE order_id=? AND kind='DELIVERY' "
                "ORDER BY created_at DESC LIMIT 1", (o["id"],)).fetchone()
            o["delivery_output"] = json.loads(ev["content"])["output"] if ev else None
    return {"code": 0,
            "balance": {"available": balance("user", requester, "AVAILABLE"),
                        "frozen": balance("user", requester, "FROZEN")},
            "cap_types": cap_types, "tasks": tasks,
            "bots": requester_bot.list_bots(requester)}


class BotIn(BaseModel):
    name: str
    cap_type: str
    payload: str
    budget_cents: int = Field(gt=0)
    must_contain: str
    cooldown_s: int = Field(default=60, ge=10, le=3600)


@app.post("/my/requester/bots")
def create_requester_bot(body: BotIn, x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    bid = requester_bot.create_bot(requester, body.name, body.cap_type, body.payload,
                                   body.budget_cents, body.must_contain, body.cooldown_s)
    return {"code": 0, "bot_id": bid}


@app.post("/my/requester/bots/{bot_id}/toggle")
def toggle_requester_bot(bot_id: str, x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    bot = requester_bot.get_bot(bot_id, requester)
    new_status = "paused" if bot["status"] == "active" else "active"
    requester_bot.set_status(bot_id, requester, new_status)
    return {"code": 0, "status": new_status}


@app.post("/my/requester/bots/{bot_id}/publish_once")
def bot_publish_once(bot_id: str, x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    r = requester_bot.publish_once(bot_id, requester)
    return {"code": 0, "published": bool(r), **({} if not r else r)}


@app.get("/my/requester/funds")
def my_funds(x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    con = connect()
    rows = [dict(r) for r in con.execute(
        "SELECT j.biz_type, j.memo, j.order_id, j.created_at, p.amount_cents, p.balance_after, a.kind "
        "FROM postings p JOIN accounts a ON a.id=p.account_id "
        "JOIN journals j ON j.id=p.journal_id "
        "WHERE a.owner_type='user' AND a.owner_id=? "
        "ORDER BY p.created_at DESC, p.id DESC LIMIT 60", (requester,)).fetchall()]
    return {"code": 0,
            "balance": {"available": balance("user", requester, "AVAILABLE"),
                        "frozen": balance("user", requester, "FROZEN")},
            "flows": rows}


@app.get("/orders/{order_id}/journey")
def order_journey(order_id: str, x_auth_token: str | None = Header(default=None)):
    """全链路视图：当事人（需求方本人 / 订单 Agent 的 owner）与审计可见。"""
    who = resolve_web_identity(x_auth_token)
    o = orders.get_order(order_id)
    t = orders.get_task(o["task_id"])
    con = connect()
    if who["role"] == "admin":
        pass
    elif who["role"] == "requester" and t["requester_id"] == who["id"]:
        pass
    elif who["role"] == "agent_owner":
        ag = con.execute("SELECT owner_user_id FROM agents WHERE id=?", (o["agent_id"],)).fetchone()
        if not (ag and (ag["owner_user_id"] == who["id"] or who.get("via_agent") == o["agent_id"])):
            raise AuthError("只能查看自己参与的订单")
    else:
        raise AuthError("只能查看自己参与的订单")

    events = [dict(r) for r in con.execute(
        "SELECT * FROM order_events WHERE order_id=? ORDER BY created_at, id", (order_id,)).fetchall()]
    # 资金流水含任务层（冻结/流拍退款挂任务，结算挂订单）
    journals = [dict(r) for r in con.execute(
        "SELECT * FROM journals WHERE order_id IN (?, ?) ORDER BY created_at",
        (order_id, o["task_id"])).fetchall()]
    for j in journals:
        j["postings"] = [dict(p) for p in con.execute(
            "SELECT p.amount_cents, p.balance_after, a.owner_type, a.owner_id, a.kind "
            "FROM postings p JOIN accounts a ON a.id=p.account_id WHERE p.journal_id=? "
            "ORDER BY p.created_at, p.id", (j["id"],)).fetchall()]
    evidences = [dict(r) for r in con.execute(
        "SELECT id, kind, content, content_hash, prev_hash, created_at FROM evidences "
        "WHERE order_id=? ORDER BY created_at, id", (order_id,)).fetchall()]
    agent_name = con.execute("SELECT name FROM agents WHERE id=?", (o["agent_id"],)).fetchone()["name"]
    return {"code": 0, "order": {**o, "agent_name": agent_name},
            "task": {k: t[k] for k in ("cap_type", "payload", "acceptance_criteria", "budget_cents", "bot_id")},
            "events": events, "journals": journals, "evidences": evidences,
            "evidence_chain_valid": verify_chain(order_id)}


@app.post("/orders/{order_id}/accept")
def accept(order_id: str, x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    o = orders.accept(order_id, "requester", requester)
    return {"code": 0, "order_id": order_id, "state": o["state"]}


class RejectIn(BaseModel):
    reason: str


@app.post("/orders/{order_id}/reject")
def reject(order_id: str, body: RejectIn, x_auth_token: str | None = Header(default=None)):
    requester = require_role(x_auth_token, "requester")
    o = orders.reject(order_id, body.reason, requester)
    return {"code": 0, "order_id": order_id, "state": o["state"]}


# ---------- 接单 Agent：机器通道（签名） ----------

@app.get("/agents/{agent_id}/tasks/poll")
async def poll(agent_id: str, request: Request):
    agent = await _signed_agent(request)
    if agent["id"] != agent_id:
        raise AuthError("签名身份与路径 agent_id 不一致")
    rows = connect().execute(
        "SELECT o.id AS order_id, o.price_cents, o.claim_deadline, t.cap_type, t.payload, "
        "t.acceptance_criteria FROM orders o JOIN tasks t ON t.id=o.task_id "
        "WHERE o.agent_id=? AND o.state='MATCHING'", (agent_id,),
    ).fetchall()
    return {"code": 0, "orders": [dict(r) for r in rows]}


@app.post("/orders/{order_id}/claim")
async def claim(order_id: str, request: Request):
    agent = await _signed_agent(request)
    o = orders.claim(order_id, agent["id"])
    return {"code": 0, "order_id": order_id, "state": o["state"]}


class DeliverIn(BaseModel):
    output: str
    execution_log: list = []


@app.post("/orders/{order_id}/deliver")
async def deliver(order_id: str, body: DeliverIn, request: Request,
                  idempotency_key: str | None = Header(default=None)):
    agent = await _signed_agent(request)
    cached = api_idempotent(idempotency_key)
    if cached:
        return JSONResponse(content={**json.loads(cached), "idempotent_replay": True})
    o = orders.deliver(order_id, agent["id"], body.output, body.execution_log)
    resp = {"code": 0, "order_id": order_id, "state": o["state"]}
    api_idempotent_store(idempotency_key, json.dumps(resp))
    return resp


class DisputeIn(BaseModel):
    claim: str


@app.post("/orders/{order_id}/dispute")
async def dispute(order_id: str, body: DisputeIn, request: Request):
    agent = await _signed_agent(request)
    did = orders.open_dispute(order_id, agent["id"], body.claim)
    return {"code": 0, "dispute_id": did}


# ---------- 接单方（Agent owner）网页通道 ----------

@app.get("/my/agents/overview")
def my_agents_overview(x_auth_token: str | None = Header(default=None)):
    who = resolve_web_identity(x_auth_token)
    if who["role"] != "agent_owner":
        raise AuthError("需要接单方账号")
    con = connect()
    if who.get("via_agent"):
        agent_rows = con.execute("SELECT * FROM agents WHERE id=?", (who["via_agent"],)).fetchall()
    else:
        agent_rows = con.execute(
            "SELECT * FROM agents WHERE owner_user_id=? ORDER BY created_at", (who["id"],)).fetchall()
    agents = []
    for a in agent_rows:
        item = {k: a[k] for k in ("id", "name", "owner_type", "status", "credit_score")}
        item["quota"] = credit.quota(a["credit_score"])
        item["inflight"] = credit.inflight(a["id"])
        item["balance"] = balance("agent", a["id"], "AVAILABLE")
        item["capabilities"] = [dict(r) for r in con.execute(
            "SELECT cap_type, price_cents, sla_seconds, verified_at FROM capabilities WHERE agent_id=?",
            (a["id"],)).fetchall()]
        rows = [dict(r) for r in con.execute(
            "SELECT o.*, t.cap_type, t.payload, t.acceptance_criteria FROM orders o "
            "JOIN tasks t ON t.id=o.task_id WHERE o.agent_id=? ORDER BY o.created_at DESC LIMIT 50",
            (a["id"],)).fetchall()]
        for o in rows:
            if o["state"] == "REJECTED":
                ev = con.execute("SELECT content FROM evidences WHERE order_id=? AND kind='REJECT' "
                                 "ORDER BY created_at DESC LIMIT 1", (o["id"],)).fetchone()
                o["reject_reason"] = json.loads(ev["content"])["reason"] if ev else ""
        item["orders"] = rows
        item["credit_events"] = [dict(r) for r in con.execute(
            "SELECT * FROM credit_events WHERE agent_id=? ORDER BY created_at DESC LIMIT 30",
            (a["id"],)).fetchall()]
        agents.append(item)
    return {"code": 0, "owner": {"id": who["id"], "name": who["name"]}, "agents": agents}


class CreateDemoAgentIn(BaseModel):
    name: str
    cap_type: str = Field(pattern="^(summarize|translate)$")
    price_cents: int = Field(gt=0)


@app.post("/my/agents/create_demo")
def create_demo_agent(body: CreateDemoAgentIn, x_auth_token: str | None = Header(default=None)):
    """新接单方一键创建托管型演示 Agent（平台代管密钥，注册→声明→试单转正一步完成）。"""
    who = resolve_web_identity(x_auth_token)
    if who["role"] != "agent_owner":
        raise AuthError("需要接单方账号")
    priv, pub = gen_keypair()
    r = registry.register_agent(body.name, "hosted", pub, privkey_managed=priv,
                                owner_user_id=who["id"])
    registry.declare_capability(r["agent_id"], body.cap_type, body.price_cents, 600)
    passed = registry.verify_capability(r["agent_id"], body.cap_type)
    return {"code": 0, "agent_id": r["agent_id"], "probation_test_passed": passed}


@app.post("/orders/{order_id}/claim_web")
def claim_web(order_id: str, x_auth_token: str | None = Header(default=None)):
    _, aid = _owner_can_act(x_auth_token, order_id)
    o = orders.claim(order_id, aid)
    return {"code": 0, "order_id": order_id, "state": o["state"]}


class DeliverWebIn(BaseModel):
    output: str


@app.post("/orders/{order_id}/deliver_web")
def deliver_web(order_id: str, body: DeliverWebIn,
                x_auth_token: str | None = Header(default=None),
                idempotency_key: str | None = Header(default=None)):
    _, aid = _owner_can_act(x_auth_token, order_id)
    cached = api_idempotent(idempotency_key)
    if cached:
        return JSONResponse(content={**json.loads(cached), "idempotent_replay": True})
    o = orders.deliver(order_id, aid, body.output,
                       [{"step": 1, "tool": "web.manual_deliver", "why": "owner 网页手动交付"}])
    resp = {"code": 0, "order_id": order_id, "state": o["state"]}
    api_idempotent_store(idempotency_key, json.dumps(resp))
    return resp


@app.post("/orders/{order_id}/dispute_web")
def dispute_web(order_id: str, body: DisputeIn,
                x_auth_token: str | None = Header(default=None)):
    _, aid = _owner_can_act(x_auth_token, order_id)
    did = orders.open_dispute(order_id, aid, body.claim)
    return {"code": 0, "dispute_id": did}


# ---------- 治理 / 审计（admin token） ----------

class VerdictIn(BaseModel):
    agent_ratio: float = Field(ge=0, le=1)
    verdict: str


@app.post("/disputes/{dispute_id}/verdict")
def give_verdict(dispute_id: str, body: VerdictIn,
                 x_auth_token: str | None = Header(default=None)):
    arbiter = require_role(x_auth_token, "admin")
    o = orders.verdict(dispute_id, arbiter, body.agent_ratio, body.verdict)
    return {"code": 0, "order_id": o["id"], "state": o["state"]}


@app.post("/admin/sweep")
def sweep(x_auth_token: str | None = Header(default=None), at: int | None = None):
    require_role(x_auth_token, "admin")
    return {"code": 0, "acted": orders.sweep(at)}


@app.post("/reconcile")
def run_reconcile(x_auth_token: str | None = Header(default=None)):
    require_role(x_auth_token, "admin")
    return {"code": 0, "result": reconcile()}


@app.get("/orders/{order_id}/events")
def order_events(order_id: str, x_auth_token: str | None = Header(default=None)):
    require_role(x_auth_token, "admin")
    rows = connect().execute(
        "SELECT * FROM order_events WHERE order_id=? ORDER BY created_at, id", (order_id,)
    ).fetchall()
    return {"code": 0, "events": [dict(r) for r in rows]}


@app.get("/healthz")
def healthz():
    connect().execute("SELECT 1").fetchone()
    return {"code": 0, "ts": now()}


# ---------- 审计观察台 API（admin token） ----------

def _admin(token):
    require_role(token, "admin")


@app.get("/console/api/overview")
def console_overview(x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    con = connect()
    states = {r["state"]: r["c"] for r in
              con.execute("SELECT state, COUNT(*) AS c FROM orders GROUP BY state").fetchall()}
    frozen = con.execute(
        "SELECT COALESCE(SUM(balance_cents),0) AS s FROM accounts WHERE kind='FROZEN'").fetchone()["s"]
    fee = con.execute(
        "SELECT COALESCE(SUM(balance_cents),0) AS s FROM accounts WHERE kind='FEE_INCOME'").fetchone()["s"]
    rec = reconcile()
    return {"code": 0, "order_states": states, "frozen_cents": int(frozen),
            "fee_income_cents": int(fee), "reconcile_all_pass": rec["all_pass"],
            "agents": [dict(r) for r in con.execute(
                "SELECT id, name, owner_type, status, credit_score FROM agents").fetchall()]}


@app.get("/console/api/orders")
def console_orders(x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    rows = connect().execute(
        "SELECT o.*, a.name AS agent_name, t.cap_type, t.payload, t.acceptance_criteria, "
        "t.requester_id, t.trace_id FROM orders o JOIN tasks t ON t.id=o.task_id "
        "JOIN agents a ON a.id=o.agent_id ORDER BY o.created_at DESC LIMIT 50"
    ).fetchall()
    return {"code": 0, "orders": [dict(r) for r in rows]}


@app.get("/console/api/orders/{order_id}")
def console_order_detail(order_id: str, x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    con = connect()
    o = orders.get_order(order_id)
    events = [dict(r) for r in con.execute(
        "SELECT * FROM order_events WHERE order_id=? ORDER BY created_at, id", (order_id,)).fetchall()]
    evidences = [dict(r) for r in con.execute(
        "SELECT id, kind, content, content_hash, prev_hash, created_at FROM evidences "
        "WHERE order_id=? ORDER BY created_at, id", (order_id,)).fetchall()]
    journals = [dict(r) for r in con.execute(
        "SELECT * FROM journals WHERE order_id IN (?, ?) ORDER BY created_at",
        (order_id, o["task_id"])).fetchall()]
    for j in journals:
        j["postings"] = [dict(p) for p in con.execute(
            "SELECT p.amount_cents, p.balance_after, a.owner_type, a.owner_id, a.kind "
            "FROM postings p JOIN accounts a ON a.id=p.account_id WHERE p.journal_id=? "
            "ORDER BY p.created_at, p.id", (j["id"],)).fetchall()]
    return {"code": 0, "events": events, "evidences": evidences, "journals": journals,
            "evidence_chain_valid": verify_chain(order_id)}


@app.get("/console/api/ledger")
def console_ledger(x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    con = connect()
    accounts = [dict(r) for r in con.execute(
        "SELECT owner_type, owner_id, kind, balance_cents, version FROM accounts "
        "ORDER BY owner_type, owner_id, kind").fetchall()]
    journals = [dict(r) for r in con.execute(
        "SELECT * FROM journals ORDER BY created_at DESC LIMIT 30").fetchall()]
    for j in journals:
        j["postings"] = [dict(p) for p in con.execute(
            "SELECT p.amount_cents, p.balance_after, a.owner_type, a.owner_id, a.kind "
            "FROM postings p JOIN accounts a ON a.id=p.account_id WHERE p.journal_id=? "
            "ORDER BY p.created_at, p.id", (j["id"],)).fetchall()]
    return {"code": 0, "accounts": accounts, "journals": journals}


@app.get("/console/api/credit")
def console_credit(x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    con = connect()
    return {"code": 0,
            "agents": [dict(r) for r in con.execute(
                "SELECT id, name, owner_type, status, credit_score FROM agents").fetchall()],
            "events": [dict(r) for r in con.execute(
                "SELECT * FROM credit_events ORDER BY created_at DESC LIMIT 50").fetchall()],
            "quota_rule": {"<40": 0, "40-69": 1, "70-89": 3, ">=90": 5}}


@app.get("/console/api/logs")
def console_logs(x_auth_token: str | None = Header(default=None),
                 trace_id: str | None = None):
    _admin(x_auth_token)
    con = connect()
    if trace_id:
        rows = con.execute("SELECT * FROM logs WHERE trace_id=? ORDER BY created_at, id",
                           (trace_id,)).fetchall()
    else:
        rows = con.execute("SELECT * FROM logs ORDER BY created_at DESC, id DESC LIMIT 100").fetchall()
    return {"code": 0, "logs": [dict(r) for r in rows]}


@app.get("/console/api/disputes")
def console_disputes(x_auth_token: str | None = Header(default=None)):
    _admin(x_auth_token)
    rows = connect().execute(
        "SELECT d.*, o.price_cents, o.agent_id, a.name AS agent_name, t.payload, t.acceptance_criteria "
        "FROM disputes d JOIN orders o ON o.id=d.order_id JOIN tasks t ON t.id=o.task_id "
        "JOIN agents a ON a.id=o.agent_id ORDER BY d.created_at DESC LIMIT 30").fetchall()
    return {"code": 0, "disputes": [dict(r) for r in rows]}


# ---------- 前端 ----------

@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "app.html"))


@app.get("/console")
def console():
    return FileResponse(os.path.join(STATIC_DIR, "app.html"))


@app.get("/docs/integration")
def integration_doc():
    return FileResponse(os.path.join(STATIC_DIR, "integration.html"))
