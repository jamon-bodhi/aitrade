"""安全：Ed25519 请求签名验证 + nonce 防重放 + 最小角色校验。

签名串（与 README/外部 Agent 约定一致）：
    method \n path \n sha256(body)hex \n timestamp \n nonce
头：X-Agent-Id / X-Timestamp / X-Nonce / X-Signature(base64)
"""
import base64
import hashlib
import os

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .db import connect, now, write_lock
from .ids import ulid

REPLAY_WINDOW_S = 300
SESSION_TTL_S = 7 * 24 * 3600

# 旧版固定 token 向后兼容（pytest / demo 脚本仍可用），映射到种子测试账号
REQUESTER_TOKEN = "demo-requester-token"
ADMIN_TOKEN = "demo-admin-token"
REQUESTER_ID = "usr_demo_req"      # 种子需求方账号（demo_requester / demo123）
AGENT_OWNER_ID = "usr_demo_agent"  # 种子接单方账号（demo_agent / demo123）
ADMIN_ID = "usr_admin"             # 种子审计账号（demo_admin / demo123）


class AuthError(Exception):
    pass


# ---------- 账号体系：注册 / 登录 / 会话 ----------

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 120_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 120_000)
        return dk.hex() == dk_hex
    except Exception:
        return False


def create_user(username: str, password: str, role: str, display_name: str = "",
                fixed_id: str | None = None) -> str:
    if role not in ("requester", "agent_owner", "admin"):
        raise AuthError("bad role")
    if not username or len(username) < 3:
        raise AuthError("用户名至少 3 个字符")
    if not password or len(password) < 6:
        raise AuthError("密码至少 6 位")
    con = connect()
    uid = fixed_id or ulid("usr")
    with write_lock():
        dup = con.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone()
        if dup:
            raise AuthError("用户名已存在")
        con.execute(
            "INSERT INTO users(id, username, password_hash, role, display_name, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (uid, username, hash_password(password), role, display_name or username, now()),
        )
    return uid


def login(username: str, password: str) -> dict:
    con = connect()
    u = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not u or not verify_password(password, u["password_hash"]):
        raise AuthError("用户名或密码错误")
    token = ulid("ses")
    with write_lock():
        con.execute("INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                    (token, u["id"], now(), now() + SESSION_TTL_S))
    return {"token": token, "user_id": u["id"], "role": u["role"],
            "display_name": u["display_name"], "username": u["username"]}


def logout(token: str):
    con = connect()
    with write_lock():
        con.execute("DELETE FROM sessions WHERE token=?", (token,))


def gen_keypair() -> tuple[str, str]:
    """返回 (privkey_b64, pubkey_b64)，raw 32 字节。"""
    priv = Ed25519PrivateKey.generate()
    priv_b = priv.private_bytes_raw()
    pub_b = priv.public_key().public_bytes_raw()
    return base64.b64encode(priv_b).decode(), base64.b64encode(pub_b).decode()


def canonical_string(method: str, path: str, body: bytes, ts: str, nonce: str) -> bytes:
    body_hash = hashlib.sha256(body or b"").hexdigest()
    return f"{method.upper()}\n{path}\n{body_hash}\n{ts}\n{nonce}".encode()


def sign_request(privkey_b64: str, method: str, path: str, body: bytes, ts: str, nonce: str) -> str:
    priv = Ed25519PrivateKey.from_private_bytes(base64.b64decode(privkey_b64))
    sig = priv.sign(canonical_string(method, path, body, ts, nonce))
    return base64.b64encode(sig).decode()


def verify_agent_request(agent_id: str, ts: str, nonce: str, signature_b64: str,
                         method: str, path: str, body: bytes) -> dict:
    """验签 + 防重放。返回 agent 行；失败抛 AuthError。"""
    con = connect()
    agent = con.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    if agent is None:
        raise AuthError("unknown agent")
    if agent["status"] == "banned":
        raise AuthError("agent banned")

    try:
        ts_i = int(ts)
    except (TypeError, ValueError):
        raise AuthError("bad timestamp")
    if abs(now() - ts_i) > REPLAY_WINDOW_S:
        raise AuthError("timestamp outside replay window")
    if not nonce or len(nonce) < 8:
        raise AuthError("nonce too short")

    # nonce 一次性：主键冲突即重放
    with write_lock():
        try:
            con.execute("INSERT INTO nonces(nonce, agent_id, created_at) VALUES (?,?,?)",
                        (nonce, agent_id, now()))
            con.commit()
        except Exception:
            con.rollback()
            raise AuthError("nonce replayed")

    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(agent["pubkey"]))
        pub.verify(base64.b64decode(signature_b64),
                   canonical_string(method, path, body, ts, nonce))
    except (InvalidSignature, ValueError, TypeError):
        raise AuthError("bad signature")
    return dict(agent)


def resolve_web_identity(token: str | None) -> dict:
    """token -> 身份。优先会话 token；兼容旧固定 token 与 agent web_token（映射到种子账号）。"""
    if not token:
        raise AuthError("请先登录（缺少 X-Auth-Token）")
    con = connect()
    # 1) 正常会话
    s = con.execute(
        "SELECT s.user_id, s.expires_at, u.role, u.display_name, u.username "
        "FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?", (token,)
    ).fetchone()
    if s:
        if s["expires_at"] < now():
            raise AuthError("登录已过期，请重新登录")
        return {"role": s["role"], "id": s["user_id"],
                "name": s["display_name"], "username": s["username"]}
    # 2) 旧版固定 token 兼容（脚本/测试）
    if token == REQUESTER_TOKEN:
        return {"role": "requester", "id": REQUESTER_ID, "name": "演示需求方", "username": "demo_requester"}
    if token == ADMIN_TOKEN:
        return {"role": "admin", "id": ADMIN_ID, "name": "演示审计员", "username": "demo_admin"}
    # 3) agent web_token -> 该 Agent 的 owner 账号
    row = con.execute(
        "SELECT id, name, owner_user_id FROM agents WHERE web_token=?", (token,)
    ).fetchone()
    if row:
        return {"role": "agent_owner", "id": row["owner_user_id"] or AGENT_OWNER_ID,
                "name": f"{row['name']} 的 owner", "username": "agent_owner",
                "via_agent": row["id"]}
    raise AuthError("登录凭证无效")


def require_role(token: str | None, role: str) -> str:
    """角色校验，返回操作者身份 id。admin 兼裁决与审计。"""
    who = resolve_web_identity(token)
    if who["role"] != role:
        raise AuthError(f"需要 {role} 角色（当前 {who['role']}）")
    return who["id"]


def api_idempotent(key: str | None):
    """API 层幂等：同 Idempotency-Key 返回首次响应。返回 (cached_json | None)。"""
    if not key:
        return None
    con = connect()
    row = con.execute("SELECT response_json FROM api_idempotency WHERE key=?", (key,)).fetchone()
    return row["response_json"] if row else None


def api_idempotent_store(key: str | None, response_json: str):
    if not key:
        return
    con = connect()
    with write_lock():
        try:
            con.execute("INSERT INTO api_idempotency(key, response_json, created_at) VALUES (?,?,?)",
                        (key, response_json, now()))
            con.commit()
        except Exception:
            con.rollback()


def new_nonce() -> str:
    return ulid("nc")
