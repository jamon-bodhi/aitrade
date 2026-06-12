"""账本：journal + posting 多腿复式记账（PostgreSQL）。

五条不变量（违反任何一条拒绝入账）：
1. journal 内 Σposting == 0
2. 余额只能由 posting 驱动（本模块是唯一写入口）
3. balance_after == 前值 ± amount，行锁 FOR UPDATE + CAS(version) 双保险
4. balance >= 0
5. journals/postings append-only
"""
from .db import connect, now, write_lock
from .ids import ulid


class LedgerError(Exception):
    pass


class InsufficientFunds(LedgerError):
    pass


def ensure_account(owner_type: str, owner_id: str, kind: str) -> str:
    con = connect()
    with write_lock():
        row = con.execute(
            "SELECT id FROM accounts WHERE owner_type=? AND owner_id=? AND kind=?",
            (owner_type, owner_id, kind),
        ).fetchone()
        if row:
            return row["id"]
        aid = ulid("acc")
        con.execute(
            "INSERT INTO accounts(id, owner_type, owner_id, kind, balance_cents, version) "
            "VALUES (?,?,?,?,0,0) ON CONFLICT DO NOTHING",
            (aid, owner_type, owner_id, kind),
        )
        return aid


def post_journal(*, key: str, biz_type: str, order_id: str | None, actor: str,
                 trace_id: str, legs: list[tuple[str, str, str, int]], memo: str = "") -> dict:
    """legs: [(owner_type, owner_id, kind, signed_amount_cents), ...]

    幂等：同 key 重复调用返回首次结果，不重复记账。
    """
    if sum(amount for *_, amount in legs) != 0:
        raise LedgerError(f"invariant L1 violated: journal legs must sum to 0, key={key}")
    if any(amount == 0 for *_, amount in legs):
        raise LedgerError("zero-amount leg not allowed")

    con = connect()
    with write_lock():
        existing = con.execute(
            "SELECT id FROM journals WHERE idempotency_key=?", (key,)
        ).fetchone()
        if existing:
            return {"journal_id": existing["id"], "duplicate": True}

        jid = ulid("jnl")
        ts = now()
        for owner_type, owner_id, kind, _ in legs:
            ensure_account(owner_type, owner_id, kind)
        try:
            con.execute("BEGIN")
            con.execute(
                "INSERT INTO journals(id, idempotency_key, biz_type, order_id, actor, trace_id, memo, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (jid, key, biz_type, order_id, actor, trace_id, memo, ts),
            )
            for owner_type, owner_id, kind, amount in legs:
                acc = con.execute(
                    "SELECT id, balance_cents, version FROM accounts "
                    "WHERE owner_type=? AND owner_id=? AND kind=? FOR UPDATE",
                    (owner_type, owner_id, kind),
                ).fetchone()
                acc_id, bal, ver = acc["id"], acc["balance_cents"], acc["version"]
                new_bal = bal + amount
                # MINT 为发行账户（资金来源，复式记账中天然负余额），不受 L4 约束
                if new_bal < 0 and kind != "MINT":
                    raise InsufficientFunds(
                        f"invariant L4: {owner_type}/{owner_id}/{kind} balance {bal} + {amount} < 0"
                    )
                cur = con.execute(
                    "UPDATE accounts SET balance_cents=?, version=version+1 WHERE id=? AND version=?",
                    (new_bal, acc_id, ver),
                )
                if cur.rowcount != 1:
                    raise LedgerError(f"invariant L3: CAS conflict on account {acc_id}")
                con.execute(
                    "INSERT INTO postings(id, journal_id, account_id, amount_cents, balance_after, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (ulid("pst"), jid, acc_id, amount, new_bal, ts),
                )
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        return {"journal_id": jid, "duplicate": False}


def balance(owner_type: str, owner_id: str, kind: str) -> int:
    con = connect()
    row = con.execute(
        "SELECT balance_cents FROM accounts WHERE owner_type=? AND owner_id=? AND kind=?",
        (owner_type, owner_id, kind),
    ).fetchone()
    return row["balance_cents"] if row else 0


def reconcile() -> dict:
    """三级对账。返回每级的 pass 与异常明细。"""
    con = connect()
    result: dict = {"L1_journal_balanced": {"pass": True, "bad": []},
                    "L2_account_vs_postings": {"pass": True, "bad": []},
                    "L3_business": {"pass": True, "bad": []}}

    # L1: 每个 journal Σposting == 0
    for r in con.execute(
        "SELECT journal_id, SUM(amount_cents) AS s FROM postings "
        "GROUP BY journal_id HAVING SUM(amount_cents) != 0"
    ).fetchall():
        result["L1_journal_balanced"]["bad"].append({"journal": r["journal_id"], "sum": int(r["s"])})

    # L2: 余额 == Σ分录；balance_after 链与流水一致
    for acc in con.execute("SELECT * FROM accounts").fetchall():
        s = con.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS s FROM postings WHERE account_id=?",
            (acc["id"],),
        ).fetchone()["s"]
        if int(s) != acc["balance_cents"]:
            result["L2_account_vs_postings"]["bad"].append(
                {"account": f'{acc["owner_type"]}/{acc["owner_id"]}/{acc["kind"]}',
                 "balance": acc["balance_cents"], "sum_postings": int(s)})
        run = 0
        for p in con.execute(
            "SELECT amount_cents, balance_after FROM postings WHERE account_id=? ORDER BY created_at, id",
            (acc["id"],),
        ).fetchall():
            run += p["amount_cents"]
            if p["balance_after"] != run:
                result["L2_account_vs_postings"]["bad"].append(
                    {"account": acc["id"], "chain_break_at": p["balance_after"], "expect": run})
                break

    # L3a: 每需求方 FROZEN == Σ未决任务预算
    for acc in con.execute("SELECT * FROM accounts WHERE kind='FROZEN'").fetchall():
        open_budget = con.execute(
            "SELECT COALESCE(SUM(budget_cents),0) AS s FROM tasks WHERE requester_id=? AND status='OPEN'",
            (acc["owner_id"],),
        ).fetchone()["s"]
        if int(open_budget) != acc["balance_cents"]:
            result["L3_business"]["bad"].append(
                {"check": "frozen_vs_open_tasks", "owner": acc["owner_id"],
                 "frozen": acc["balance_cents"], "open_tasks_budget": int(open_budget)})

    # L3b: 终态订单与结算 journal 一一对应
    for o in con.execute("SELECT id, state FROM orders WHERE state IN ('SETTLED','REFUNDED')").fetchall():
        jn = con.execute(
            "SELECT COUNT(*) AS c FROM journals WHERE order_id=? AND biz_type IN ('RELEASE','REFUND','SPLIT')",
            (o["id"],),
        ).fetchone()["c"]
        if jn != 1:
            result["L3_business"]["bad"].append(
                {"check": "terminal_order_has_one_settlement_journal", "order": o["id"],
                 "state": o["state"], "journals": jn})

    for k in ("L1_journal_balanced", "L2_account_vs_postings", "L3_business"):
        result[k]["pass"] = not result[k]["bad"]
    result["all_pass"] = all(result[k]["pass"] for k in
                             ("L1_journal_balanced", "L2_account_vs_postings", "L3_business"))
    return result
