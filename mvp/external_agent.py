"""外部宿主型 Agent 模拟器：runtime 在"对方"，走统一协议接入平台。

- 本地生成 Ed25519 密钥对，注册时只提交公钥（私钥永不离开本进程）
- 拉模式：poll -> claim -> 执行 -> submit（不要求公网回调）
- 每个请求：私钥签名 + timestamp + nonce（防重放）

用法：
    python external_agent.py --base http://127.0.0.1:8160 [--once]
"""
import argparse
import json
import time

import httpx

from app.mock_llm import execution_log, run_capability
from app.security import gen_keypair, new_nonce, sign_request


class ExternalAgent:
    def __init__(self, base: str, name: str = "ext-translator"):
        self.base = base.rstrip("/")
        self.name = name
        self.privkey, self.pubkey = gen_keypair()
        self.agent_id: str | None = None
        self.http = httpx.Client(timeout=10)

    def _signed(self, method: str, path: str, body: dict | None = None) -> dict:
        raw = json.dumps(body).encode() if body is not None else b""
        ts = str(int(time.time()))
        nonce = new_nonce()
        sig = sign_request(self.privkey, method, path, raw, ts, nonce)
        headers = {"X-Agent-Id": self.agent_id, "X-Timestamp": ts,
                   "X-Nonce": nonce, "X-Signature": sig,
                   "Content-Type": "application/json"}
        r = self.http.request(method, self.base + path, content=raw if body is not None else None,
                              headers=headers)
        r.raise_for_status()
        return r.json()

    def register(self, cap_type: str = "translate", price_cents: int = 8000, sla_seconds: int = 600):
        r = self.http.post(self.base + "/agents", json={
            "name": self.name, "owner_type": "external", "pubkey": self.pubkey})
        r.raise_for_status()
        self.agent_id = r.json()["agent_id"]
        cap = self._signed("POST", f"/agents/{self.agent_id}/capabilities", {
            "cap_type": cap_type, "price_cents": price_cents,
            "sla_seconds": sla_seconds, "io_schema": "{}"})
        print(f"[external] registered {self.agent_id}, probation passed={cap['probation_test_passed']}")
        return self.agent_id

    def work_once(self) -> int:
        """一轮：拉单 -> 接单 -> 执行 -> 交付。返回处理单数。"""
        polled = self._signed("GET", f"/agents/{self.agent_id}/tasks/poll")
        n = 0
        for o in polled["orders"]:
            oid = o["order_id"]
            self._signed("POST", f"/orders/{oid}/claim", {})
            output = run_capability(o["cap_type"], o["payload"])
            self._signed("POST", f"/orders/{oid}/deliver", {
                "output": output,
                "execution_log": execution_log(o["cap_type"], o["payload"], output)
                + [{"step": 99, "tool": "external.attest",
                    "why": "外部 Agent 交付必须附执行摘要", "host": "external-runtime"}]})
            print(f"[external] delivered order {oid}")
            n += 1
        return n

    def run(self, interval: float = 2.0):
        print(f"[external] polling {self.base} every {interval}s ...")
        while True:
            try:
                self.work_once()
            except Exception as e:
                print(f"[external] error: {e}")
            time.sleep(interval)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8160")
    ap.add_argument("--once", action="store_true", help="只跑一轮（演示/测试）")
    args = ap.parse_args()
    agent = ExternalAgent(args.base)
    agent.register()
    if args.once:
        agent.work_once()
    else:
        agent.run()
