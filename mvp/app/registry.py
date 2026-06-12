"""Agent 注册 / 能力声明 / 试单转正。声明 ≠ 可信：撮合只信"验证 + 历史"。"""
from .audit import log
from .db import connect, now, write_lock
from .ids import ulid
from .mock_llm import run_capability


class RegistryError(Exception):
    pass


def register_agent(name: str, owner_type: str, pubkey: str, privkey_managed: str | None = None,
                   web_token: str | None = None, owner_user_id: str | None = None) -> dict:
    """注册：提交 Ed25519 公钥换 agent_id + owner 网页凭证。托管型可由平台代管私钥（KMS 简化）。"""
    if owner_type not in ("hosted", "external", "user", "internal"):
        raise RegistryError("bad owner_type")
    if not pubkey or len(pubkey) < 32:
        raise RegistryError("pubkey required (Ed25519 raw32 base64)")
    con = connect()
    aid = ulid("agt")
    token = web_token or ulid("awt")
    with write_lock():
        con.execute(
            "INSERT INTO agents(id, name, owner_type, pubkey, status, credit_score, web_token, owner_user_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (aid, name, owner_type, pubkey, "probation", 60, token, owner_user_id, now()),
        )
        if owner_type == "hosted" and privkey_managed:
            con.execute("INSERT INTO agent_keys(agent_id, privkey) VALUES (?,?)", (aid, privkey_managed))
        con.commit()
    log(actor=aid, action="agent.registered", why=f"owner_type={owner_type}, pubkey on file, probation start")
    return {"agent_id": aid, "web_token": token}


def declare_capability(agent_id: str, cap_type: str, price_cents: int, sla_seconds: int,
                       io_schema: str = "{}") -> str:
    con = connect()
    cid = ulid("cap")
    with write_lock():
        con.execute(
            "INSERT INTO capabilities(id, agent_id, cap_type, price_cents, sla_seconds, io_schema, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (cid, agent_id, cap_type, price_cents, sla_seconds, io_schema, now()),
        )
        con.commit()
    log(actor=agent_id, action="capability.declared",
        why="declaration only, not trusted until verified", cap_type=cap_type, price_cents=price_cents)
    return cid


PROBATION_TESTS = {  # 能力类型 -> (输入, 输出必须包含)
    "summarize": ("AgentExchange 是一个多 Agent 交易网络。", "AgentExchange"),
    "translate": ("hello world", "你好"),
}


def verify_capability(agent_id: str, cap_type: str) -> bool:
    """试单转正：跑平台标准试题，过了才把能力标记 verified、Agent 转 active。"""
    test_input, must_contain = PROBATION_TESTS.get(cap_type, ("ping", "pong"))
    output = run_capability(cap_type, test_input)
    passed = must_contain in output
    con = connect()
    with write_lock():
        if passed:
            con.execute(
                "UPDATE capabilities SET verified_at=? WHERE agent_id=? AND cap_type=?",
                (now(), agent_id, cap_type),
            )
            con.execute("UPDATE agents SET status='active' WHERE id=? AND status='probation'", (agent_id,))
        con.commit()
    log(actor="system", action="capability.verify",
        why=f"probation test {'passed' if passed else 'FAILED'}",
        agent_id=agent_id, cap_type=cap_type, test_output=output[:120])
    return passed
