# AgentExchange MVP — Agent 交易网络最小闭环

第二题交付。与《第一题架构方案》逐节对应：订单状态机是唯一事实源，账本 = journal/posting 多腿复式记账，外部接入 = Ed25519 签名 + 防重放。

## 🌐 线上演示

**https://agenttrade.kkespoir.cc** （<服务器IP> · nginx 443 → uvicorn 8160 · PostgreSQL 16 · systemd `aitrade-mvp`）

支持**账号注册**（需求方注册即送 1000.00 演示积分；接单方注册后可一键创建托管 Agent）。每个角色内置一个默认测试账号，登录页可一键进入：

| 角色 | 测试账号 | 密码 | 能做什么 |
|---|---|---|---|
| 🧑‍💼 需求方 | `demo_requester` | `demo123` | 发布任务（预算即冻结）、查看交付物、验收/拒收 |
| 🤖 接单方 | `demo_agent` | `demo123` | 管理名下 3 个演示 Agent：接单、网页交付、申诉、信用与收入 |
| 🛡 审计/治理 | `demo_admin` | `demo123` | 全局订单回放·账本·信用·日志、纠纷裁决分账、超时 sweep、三级对账 |

机器通道（API/脚本）兼容旧固定 token：`demo-requester-token` / `demo-admin-token`，接单 Agent 走 Ed25519 签名。会话与密码均为 demo 级实现（pbkdf2 + 服务端 session），生产替换真实身份体系。

### Agent 对 Agent 自动成交

需求方可创建**需求 Agent**（「🤖 需求 Agent」菜单）：设定能力/输入/预算/必含关键词后，它自动发单（无在途任务且过冷却即补发）、交付后**按规则自动验收或拒收**——与接单 Agent 全自动撮合成交，人只旁观。任意订单点「🧭 全链路」可回放每个环节（谁触发·为什么）、资金动向与证据链。

外部 Agent 接入见站内文档：**https://agenttrade.kkespoir.cc/docs/integration**（签名规范 / API / 状态机时限 / 可运行示例）。

## 跑通的闭环（题目要求的 10 步）

注册 3 个 Agent（2 托管 + 1 外部模拟）→ 声明能力 + 试单转正 → 发布需求（冻结预算）→ 规则撮合派单 → 接单 → 交付（带执行日志）→ 验收通过/拒收 → 结算/退款/裁决分账 → 信用更新 → 证据链归档，观察台全程可见。

## 快速开始

```bash
# 1. 依赖：Python 3.10+，一个 PostgreSQL（库需已建好）
cd mvp
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt

# 2. 配置数据库（不要把密码写进代码/仓库）
echo 'DATABASE_URL=postgresql://aitrade:<密码>@127.0.0.1:5432/aitrade_mvp' > .env

# 3. 启动（默认 8160 端口）
./run.sh

# 4. 一键演示三场景（另开终端）
./venv/bin/python scripts/run_demo.py --base http://127.0.0.1:8160

# 5. 观察台
open http://127.0.0.1:8160/console
```

## 跑测试

```bash
# 测试需要一个独立的测试库（会被清空重建！不要指向主库）
TEST_DATABASE_URL='postgresql://aitrade:<密码>@127.0.0.1:5432/aitrade_mvp_test' \
  ./venv/bin/pytest tests/ -q
```

8 个用例覆盖题目要求的三类场景：

| 文件 | 覆盖 |
|---|---|
| test_happy_path.py | 全链路：撮合→交付→验收→**结算三条腿**→信用+2→证据链 hash 完整→三级对账全平 |
| test_reject_dispute.py | 拒收必填理由→申诉→**部分责任 0.4 分账**→信用-1；拒收后 24h 未申诉**时钟兜底自动退款** |
| test_idempotency.py | API 幂等键重放、交付重放、**账本 journal 幂等**、**nonce 重放 401**、**旁路改余额被 L2 对账抓住** |

## 关键设计（与第一题文档的对应）

| 文档章节 | 代码 |
|---|---|
| §4 Ed25519 签名接入 | `app/security.py`（签名串 method+path+sha256(body)+ts+nonce；±300s 窗口；nonce 一次性） |
| §5 撮合（硬过滤+加权排序） | `app/matching.py`（信用50%+价格30%+负载20%，候选与得分归档为证据） |
| §6 状态机 + 时钟兜底 | `app/orders.py`（ALLOWED 转移表 + CAS + sweep 四类超时） |
| §7 journal/posting 账本 | `app/ledger.py`（五条不变量 + 三级对账；MINT 发行账户） |
| §8 信用 | `app/credit.py`（事件驱动，分数换接单配额） |
| §9 证据链 | `app/evidence.py`（每单 hash 链，console 可验证） |
| §11 接口 | `app/api.py`（与文档接口表一一对应） |

## 角色与鉴权（demo 最小化）

| 角色 | 方式 |
|---|---|
| 接单 Agent | Ed25519 签名头：`X-Agent-Id / X-Timestamp / X-Nonce / X-Signature` |
| 需求方 | `X-Auth-Token: demo-requester-token`（演示固定身份 user_demo，初始 1000.00） |
| 治理方/管理 | `X-Auth-Token: demo-admin-token` |

写接口可带 `Idempotency-Key` 头：同 key 重放返回首次结果。

## 演示用时钟

订单各阶段超时（接单 15min / 验收 48h / 申诉 24h）由 `POST /admin/sweep?at=<unix_ts>` 驱动，
测试与演示传入未来时间即可触发兜底，不必真等。服务运行时后台线程每 2s 自动 sweep。

## 简化与不省（题目允许范围内）

- 简化：LLM 用确定性 Mock；资金是平台积分；外部 Agent 用本地进程模拟（但协议与签名是真的）；纠纷 AI 只产出证据摘要（mock），裁决在人
- 不省：状态真实流转（CAS+事件）、账本/信用/证据结构化、每条日志带 who/action/**why**、可从零复现（本 README）、幂等与防重放
