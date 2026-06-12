import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.security import gen_keypair, new_nonce, sign_request  # noqa: E402

REQ = {"X-Auth-Token": "demo-requester-token"}
ADM = {"X-Auth-Token": "demo-admin-token"}


@pytest.fixture()
def client():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set (need a postgres test db)")
    os.environ["DISABLE_WORKER"] = "1"
    os.environ["DISABLE_BOOTSTRAP"] = "1"
    from app import db
    db.reset_for_tests(url)
    db.connect()
    db.drop_all_for_tests()
    from app.api import app
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        yield c


class AgentClient:
    """带 Ed25519 签名的 Agent 测试客户端（私钥仅在本对象内）。"""

    def __init__(self, client, name="t-agent", owner_type="external"):
        self.c = client
        self.priv, self.pub = gen_keypair()
        r = client.post("/agents", json={"name": name, "owner_type": owner_type, "pubkey": self.pub})
        assert r.status_code == 200, r.text
        self.id = r.json()["agent_id"]
        self.web_token = r.json()["web_token"]

    def declare(self, cap_type, price_cents, sla=600):
        r = self.signed("POST", f"/agents/{self.id}/capabilities",
                        {"cap_type": cap_type, "price_cents": price_cents,
                         "sla_seconds": sla, "io_schema": "{}"})
        assert r.json()["probation_test_passed"] is True
        return r

    def signed(self, method, path, body=None, idem=None, ts=None, nonce=None):
        raw = json.dumps(body).encode() if body is not None else b""
        ts = ts or str(int(time.time()))
        nonce = nonce or new_nonce()
        headers = {"X-Agent-Id": self.id, "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": sign_request(self.priv, method, path, raw, ts, nonce),
                   "Content-Type": "application/json"}
        if idem:
            headers["Idempotency-Key"] = idem
        return self.c.request(method, path, content=raw if body is not None else None, headers=headers)


def publish(client, cap_type="translate", budget=9000, payload="hello world",
            criteria="中文翻译", idem=None):
    headers = dict(REQ)
    if idem:
        headers["Idempotency-Key"] = idem
    r = client.post("/tasks", headers=headers, json={
        "cap_type": cap_type, "payload": payload,
        "budget_cents": budget, "acceptance_criteria": criteria})
    assert r.status_code == 200, r.text
    return r.json()


def bal(owner_type, owner_id, kind):
    from app.ledger import balance
    return balance(owner_type, owner_id, kind)
