"""PostgreSQL 持久化层。

- DSN 只从环境变量 DATABASE_URL 读取（不在代码里写死密码）
- 适配器把 sqlite 风格 `?` 占位符转成 psycopg2 的 `%s`，业务模块 SQL 保持简洁
- 单连接 + 进程内全局写锁（MVP 单进程部署；并发正确性另有行锁 FOR UPDATE 兜底）
- 主键全部 ULID 字符串，金额一律 BIGINT 分
"""
import os
import threading
import time

import psycopg2
import psycopg2.extras

_lock = threading.RLock()
_con = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  owner_type TEXT NOT NULL CHECK(owner_type IN ('hosted','external','user','internal')),
  pubkey TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'probation' CHECK(status IN ('probation','active','banned')),
  credit_score BIGINT NOT NULL DEFAULT 60,
  web_token TEXT,                                -- Agent owner 网页登录凭证（demo 级）
  created_at BIGINT NOT NULL
);
ALTER TABLE agents ADD COLUMN IF NOT EXISTS web_token TEXT;
CREATE TABLE IF NOT EXISTS agent_keys (
  agent_id TEXT PRIMARY KEY,
  privkey TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capabilities (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  cap_type TEXT NOT NULL,
  price_cents BIGINT NOT NULL CHECK(price_cents > 0),
  sla_seconds BIGINT NOT NULL,
  io_schema TEXT NOT NULL DEFAULT '{}',
  verified_at BIGINT,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  requester_id TEXT NOT NULL,
  cap_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  budget_cents BIGINT NOT NULL CHECK(budget_cents > 0),
  acceptance_criteria TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','DONE','REFUNDED','CANCELLED')),
  trace_id TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS bot_id TEXT;
CREATE TABLE IF NOT EXISTS requester_bots (    -- 需求方 Agent：自动发单 + 自动验收
  id TEXT PRIMARY KEY,
  requester_user_id TEXT NOT NULL,
  name TEXT NOT NULL,
  cap_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  budget_cents BIGINT NOT NULL CHECK(budget_cents > 0),
  must_contain TEXT NOT NULL,                  -- 自动验收规则：交付物必须包含该关键词
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused')),
  cooldown_s BIGINT NOT NULL DEFAULT 60,
  last_publish_at BIGINT NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  agent_id TEXT NOT NULL REFERENCES agents(id),
  price_cents BIGINT NOT NULL,
  state TEXT NOT NULL,
  round BIGINT NOT NULL DEFAULT 1,
  claim_deadline BIGINT,
  sla_deadline BIGINT,
  accept_deadline BIGINT,
  appeal_deadline BIGINT,
  created_at BIGINT NOT NULL,
  updated_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
  id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL,
  from_state TEXT,
  to_state TEXT NOT NULL,
  actor TEXT NOT NULL,
  reason TEXT NOT NULL,
  trace_id TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,
  owner_type TEXT NOT NULL,
  owner_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('AVAILABLE','FROZEN','FEE_INCOME','PENALTY_INCOME','MINT')),
  balance_cents BIGINT NOT NULL DEFAULT 0 CHECK(kind = 'MINT' OR balance_cents >= 0),
  version BIGINT NOT NULL DEFAULT 0,
  UNIQUE(owner_type, owner_id, kind)
);
CREATE TABLE IF NOT EXISTS journals (
  id TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,
  biz_type TEXT NOT NULL CHECK(biz_type IN ('SEED','FREEZE','RELEASE','REFUND','SPLIT','PENALTY')),
  order_id TEXT,
  actor TEXT NOT NULL,
  trace_id TEXT NOT NULL,
  memo TEXT NOT NULL DEFAULT '',
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS postings (
  id TEXT PRIMARY KEY,
  journal_id TEXT NOT NULL REFERENCES journals(id),
  account_id TEXT NOT NULL REFERENCES accounts(id),
  amount_cents BIGINT NOT NULL,
  balance_after BIGINT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS credit_events (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  order_id TEXT,
  event_type TEXT NOT NULL,
  delta BIGINT NOT NULL,
  score_after BIGINT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidences (
  id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  content TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  prev_hash TEXT NOT NULL DEFAULT '',
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS disputes (
  id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL UNIQUE,
  opener TEXT NOT NULL,
  claim TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','RESOLVED')),
  verdict TEXT,
  agent_ratio DOUBLE PRECISION,
  arbiter TEXT,
  created_at BIGINT NOT NULL,
  resolved_at BIGINT
);
CREATE TABLE IF NOT EXISTS logs (
  id TEXT PRIMARY KEY,
  trace_id TEXT NOT NULL,
  order_id TEXT,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  why TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('requester','agent_owner','admin')),
  display_name TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id),
  created_at BIGINT NOT NULL,
  expires_at BIGINT NOT NULL
);
ALTER TABLE agents ADD COLUMN IF NOT EXISTS owner_user_id TEXT;
CREATE TABLE IF NOT EXISTS nonces (
  nonce TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_idempotency (
  key TEXT PRIMARY KEY,
  response_json TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(state);
CREATE INDEX IF NOT EXISTS idx_postings_journal ON postings(journal_id);
CREATE INDEX IF NOT EXISTS idx_postings_account ON postings(account_id);
CREATE INDEX IF NOT EXISTS idx_events_order ON order_events(order_id);
CREATE INDEX IF NOT EXISTS idx_evidence_order ON evidences(order_id);
CREATE INDEX IF NOT EXISTS idx_logs_trace ON logs(trace_id);
"""


class PgConn:
    """psycopg2 薄封装：`?` -> `%s`，RealDictCursor，返回 cursor 以便链式 fetch。"""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql: str, params=()):
        cur = self.raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql.replace("?", "%s"), params if params else None)
        return cur

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def dsn() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required, e.g. postgresql://user:pass@host:5432/aitrade_mvp")
    return url


def connect() -> PgConn:
    global _con
    with _lock:
        if _con is None:
            raw = psycopg2.connect(dsn())
            # autocommit：普通语句即发即提交，避免共享连接挂起隐式事务；
            # 多腿记账的原子性由 ledger.post_journal 内显式 BEGIN/COMMIT 保证。
            raw.autocommit = True
            con = PgConn(raw)
            con.execute(SCHEMA)
            _con = con
        return _con


def reset_for_tests(database_url: str):
    """测试用：切换 DSN 并重置连接缓存。"""
    global _con
    with _lock:
        if _con is not None:
            try:
                _con.close()
            except Exception:
                pass
            _con = None
        os.environ["DATABASE_URL"] = database_url


def drop_all_for_tests():
    """测试用：清空 schema（仅测试库调用）。"""
    con = connect()
    with _lock:
        con.execute("""
        DROP TABLE IF EXISTS postings, journals, accounts, order_events, orders, tasks,
          credit_events, evidences, disputes, logs, nonces, api_idempotency,
          capabilities, agent_keys, agents, sessions, users, requester_bots CASCADE
        """)
        con.commit()
        con.execute(SCHEMA)
        con.commit()


def write_lock():
    return _lock


def now() -> int:
    return int(time.time())
