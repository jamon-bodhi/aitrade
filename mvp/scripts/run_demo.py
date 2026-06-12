"""一键演示：注册 3 个受控 Agent，跑通三条链路（happy / 拒收纠纷 / 幂等），最后对账。

against 运行中的服务：
    python scripts/run_demo.py --base http://127.0.0.1:8160
"""
import argparse
import json
import sys
import time

import httpx

sys.path.insert(0, ".")
from app.security import gen_keypair, new_nonce, sign_request  # noqa: E402

REQ = {"X-Auth-Token": "demo-requester-token"}
ADM = {"X-Auth-Token": "demo-admin-token"}


class Signer:
    """演示用：托管 Agent 注册也走公钥协议（私钥由本脚本临时代管）。"""

    def __init__(self, base, http):
        self.base, self.http = base, http

    def reg(self, name, owner_type, cap_type, price_cents, sla=600):
        priv, pub = gen_keypair()
        r = self.http.post(self.base + "/agents",
                           json={"name": name, "owner_type": owner_type, "pubkey": pub})
        r.raise_for_status()
        aid = r.json()["agent_id"]
        body = {"cap_type": cap_type, "price_cents": price_cents, "sla_seconds": sla, "io_schema": "{}"}
        self.signed(priv, aid, "POST", f"/agents/{aid}/capabilities", body)
        return aid, priv

    def signed(self, priv, aid, method, path, body=None, idem=None):
        raw = json.dumps(body).encode() if body is not None else b""
        ts, nonce = str(int(time.time())), new_nonce()
        headers = {"X-Agent-Id": aid, "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": sign_request(priv, method, path, raw, ts, nonce),
                   "Content-Type": "application/json"}
        if idem:
            headers["Idempotency-Key"] = idem
        r = self.http.request(method, self.base + path,
                              content=raw if body is not None else None, headers=headers)
        if r.status_code >= 400:
            print("  !! ", r.status_code, r.text[:200])
        r.raise_for_status()
        return r.json()


def main(base: str):
    http = httpx.Client(timeout=15)
    s = Signer(base, http)
    step = lambda msg: print(f"\n=== {msg} ===")

    step("0. 健康检查")
    print(http.get(base + "/healthz").json())

    step("1. 注册 3 个受控 Agent（2 托管 + 1 外部模拟），声明能力并试单转正")
    a1, _ = s.reg("hosted-summarizer", "hosted", "summarize", 6000)
    a2, _ = s.reg("hosted-translator", "hosted", "translate", 9000)  # 报价高于外部，让场景B派给外部
    a3, k3 = s.reg("ext-translator", "external", "translate", 8000)
    print(f"  hosted: {a1}, {a2}; external: {a3}")

    step("2. 场景 A · happy path：发布摘要需求 -> 托管 Agent 自动接单交付")
    t1 = http.post(base + "/tasks", headers={**REQ, "Idempotency-Key": "demo-task-A"},
                   json={"cap_type": "summarize",
                         "payload": "AgentExchange 是一个多 Agent 共生生态平台，本 Demo 跑通注册、撮合、交付、验收、结算、信用与证据闭环。",
                         "budget_cents": 10000,
                         "acceptance_criteria": "输出以『摘要：』开头，长度不超过 80 字"}).json()
    print("  发布:", t1)
    oid1 = t1["order_id"]
    for _ in range(15):  # 等托管 worker 自动 claim+deliver
        time.sleep(1)
        st = http.get(f"{base}/console/api/orders", headers=ADM).json()
        cur = next(o for o in st["orders"] if o["id"] == oid1)
        if cur["state"] == "DELIVERED":
            break
    print("  交付后状态:", cur["state"])
    print("  验收:", http.post(f"{base}/orders/{oid1}/accept", headers=REQ).json())

    step("3. 场景 B · 拒收 -> 申诉 -> 部分责任裁决（外部 Agent 走签名协议）")
    t2 = http.post(base + "/tasks", headers={**REQ, "Idempotency-Key": "demo-task-B"},
                   json={"cap_type": "translate", "payload": "hello agent trade world",
                         "budget_cents": 9000,
                         "acceptance_criteria": "中文翻译，保留专有名词"}).json()
    print("  发布:", t2)
    oid2 = t2["order_id"]
    # 外部 Agent 拉单->接单->交付（t2 预算 9000，两个 translate 候选中外部价 8000 信用同分，
    # 托管 7000 更便宜会中选——所以这里直接看派给谁，谁中选谁交付）
    cur = next(o for o in http.get(f"{base}/console/api/orders", headers=ADM).json()["orders"] if o["id"] == oid2)
    if cur["agent_id"] == a3:
        s.signed(k3, a3, "GET", f"/agents/{a3}/tasks/poll")  # 统一协议动词①：拉单
        s.signed(k3, a3, "POST", f"/orders/{oid2}/claim", {})
        s.signed(k3, a3, "POST", f"/orders/{oid2}/deliver",
                 {"output": "你好 智能体 交易 世界", "execution_log": [
                     {"step": 1, "tool": "external.translate", "why": "外部 runtime 执行"}]})
    else:
        for _ in range(15):
            time.sleep(1)
            cur = next(o for o in http.get(f"{base}/console/api/orders", headers=ADM).json()["orders"] if o["id"] == oid2)
            if cur["state"] == "DELIVERED":
                break
    print("  拒收:", http.post(f"{base}/orders/{oid2}/reject", headers=REQ,
                              json={"reason": "专有名词 Agent 不应翻译为『智能体』"}).json())
    agent2 = cur["agent_id"]
    if agent2 == a3:
        d = s.signed(k3, a3, "POST", f"/orders/{oid2}/dispute",
                     {"claim": "验收标准未指明哪些是专有名词，已按通用规则翻译"})
    else:
        # 托管 Agent 申诉由平台代签
        d = {"dispute_id": None}
        print("  (订单派给了托管 Agent，演示用 admin 直接裁决路径)")
    if d.get("dispute_id"):
        print("  裁决:", http.post(f"{base}/disputes/{d['dispute_id']}/verdict", headers=ADM,
                                  json={"agent_ratio": 0.4,
                                        "verdict": "标准确有歧义，双方各担部分责任"}).json())

    step("4. 场景 C · 幂等：同一 Idempotency-Key 重复发布只生效一次")
    r1 = http.post(base + "/tasks", headers={**REQ, "Idempotency-Key": "demo-task-C"},
                   json={"cap_type": "summarize", "payload": "幂等性测试任务",
                         "budget_cents": 7000, "acceptance_criteria": "任意"}).json()
    r2 = http.post(base + "/tasks", headers={**REQ, "Idempotency-Key": "demo-task-C"},
                   json={"cap_type": "summarize", "payload": "幂等性测试任务",
                         "budget_cents": 7000, "acceptance_criteria": "任意"}).json()
    print("  第一次:", r1["task_id"], "| 第二次（重放）:", r2["task_id"],
          "| 同一任务:", r1["task_id"] == r2["task_id"])
    oid3 = r1["order_id"]
    for _ in range(15):
        time.sleep(1)
        cur = next(o for o in http.get(f"{base}/console/api/orders", headers=ADM).json()["orders"] if o["id"] == oid3)
        if cur["state"] == "DELIVERED":
            break
    http.post(f"{base}/orders/{oid3}/accept", headers=REQ)

    step("5. 三级对账")
    rec = http.post(base + "/reconcile", headers=ADM).json()["result"]
    print(json.dumps({k: v["pass"] if isinstance(v, dict) else v for k, v in rec.items()},
                     ensure_ascii=False, indent=2))

    step("6. 账本与信用快照")
    led = http.get(f"{base}/console/api/ledger", headers=ADM).json()
    for a in led["accounts"]:
        print(f"  {a['owner_type']}/{a['owner_id']}/{a['kind']}: {a['balance_cents']/100:.2f}")
    cr = http.get(f"{base}/console/api/credit", headers=ADM).json()
    for a in cr["agents"]:
        print(f"  credit {a['name']}: {a['credit_score']}")

    print(f"\n✅ Demo 完成。打开 {base}/console 查看观察台。")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8160")
    main(ap.parse_args().base)
