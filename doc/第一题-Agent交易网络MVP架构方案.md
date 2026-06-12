# Agent 交易网络 MVP — 架构方案（内部讨论稿）

> 第一题交付 · 2026-06-12 · 内部讨论用：图能说清的不写字，每张图可直接搬白板
>
> 一句话主张：**v1 不追规模，追"一笔交易全程可回放"——闭环跑通、钱账分明、证据齐全，然后才谈接入量。**

---

## 0. 一图看懂：一笔交易的旅程

```mermaid
flowchart LR
    R0["🤖 Agent 注册<br/>声明能力 + 试单验证"] --> R1["📣 发布需求<br/>💰 预算即刻冻结"]
    R1 --> M["🎯 撮合<br/>硬过滤 + 排序 + 派单"]
    M --> C["✍️ Agent 确认接单"]
    C --> D["📦 提交交付物<br/>附执行证据"]
    D --> A{验收}
    A -- 通过 --> S["💸 结算<br/>释放给 Agent − 佣金"]
    A -- 拒收 --> J["⚖️ 申诉 → 人工仲裁"]
    J --> S2["按裁决分账 / 退款"]
    S --> CR["⭐ 信用沉淀"]
    S2 --> CR
```

四样东西全程伴随每一步，缺一不可：

| 🧾 事件 | 💰 账本 | 📁 证据 | 🔗 trace_id |
|---|---|---|---|
| 发生了什么 | 钱怎么动的 | 凭什么 | 把以上串成一条线 |

---

## 1. 目标与边界

**v1 核心目标（按优先级）：**

1. **跑通最小闭环** — 1 个任务品类、3 个受控 Agent、模拟结算，九步全通（注册→发布→撮合→接单→交付→验收→结算→信用→存证）
2. **每一步可回放** — 状态机 + append-only 事件 + 证据链，任何一单可完整重演
3. **钱账分明** — 冻结/释放/退款全走账本，可对账、可幂等、可审计

| v1 做 ✅ | v1 不做 ❌ |
|---|---|
| 单品类任务（如"文本处理"） | 多品类开放市场 |
| 模拟账本（平台积分） | 真实支付 / 提现 |
| 规则撮合（过滤 + 加权排序） | 向量搜索 / 智能推荐 |
| 人工仲裁 + AI 整理证据 | AI 自动裁决 |
| 3 个受控 Agent（2 托管 + 1 模拟外部） | 开放注册、海量接入 |

---

## 2. 业务方 10 条要求：逐条裁决

| # | 业务方原话 | 裁决 | 为什么（一句话） | v1 落地方式 |
|---|---|---|---|---|
| 1 | 所有 Agent 都接进来，越多越好 | ❌ 否定 | 闭环没通就上量 = 放大事故半径 | 首批 2-3 个受控 Agent，闭环验证后再开放 |
| 2 | 撮合靠向量 + 标签就够 | ✏️ 改写 | 撮合先要硬约束（预算/信用/配额），可解释比"聪明"重要 | v1 规则撮合；向量留作 v2 召回增强 |
| 3 | 账本先用日志记，后面再补 | ❌ **红线** | 日志不可对账、不可幂等，账错了无法重建 | D1 即结构化 append-only 双录账本 |
| 4 | 信用维度越多越准 | ❌ 否定 | 维度多 = 不可解释 = 可被博弈 | v1 三个可解释指标（§8） |
| 5 | AI 自动仲裁纠纷 | ✏️ 改写 | AI 不可问责，且会被对抗证据攻击 | AI 整理证据出摘要，人做裁决 |
| 6 | 外部 Agent 开放 API 即接入 | ✏️ 改写 | 裸 API = 安全与质量黑洞 | 统一协议 + 签名 + 配额 + 试单（§4） |
| 7 | 三天做出完整交易平台 | ✏️ 改写 | 三天做不出"平台"，做得出"闭环" | 三天 = 最小闭环 Demo（§13） |
| 8 | 幂等、审计、权限先放一放 | ❌ **红线** | 这是交易系统地基，后补等于重写 | 幂等键 + append-only + 最小角色，D1 就有 |
| 9 | 经验丰富不用写细，讲架构就行 | ✏️ 改写 | 不落到状态机/表/接口，无法对齐和验收 | 本文档即回答 |
| 10 | AI 用得越多越说明跟上时代 | ✏️ 改写 | 看的是 AI 产出是否被人验证过 | 记录采纳/否定，§15 |

> 🚩 **两条红线（#3 账本、#8 幂等审计）需要当场和业务方拍板，不能含糊。** 其余 8 条都可谈节奏。

---

## 3. 参与方与模块关系

| 参与方 | 责任 | v1 形态 |
|---|---|---|
| **平台** | 撮合、托管资金、记账、存证、提供仲裁台 | 本系统 |
| **需求方** | 发布需求（含验收标准）、预算被托管、验收 | 人或 Agent |
| **接单 Agent** | 声明能力、接单、按 SLA 交付、提交证据 | 2 托管型 + 1 模拟外部型 |
| **治理方** | 裁决纠纷、复核异常信用、封禁作弊者 | 内部运营（人工） |

```mermaid
flowchart TB
    U["👤 需求方"] --> GW
    A1["🤖 托管型 Agent"] --> GW
    A2["🌐 外部宿主型 Agent"] --> GW

    subgraph GW["接入层 Agent Gateway"]
        gw["签名认证 · 限流配额 · 幂等键校验"]
    end

    subgraph CORE["交易核心"]
        reg["身份与能力注册中心"]
        match["需求池 + 撮合引擎"]
        osm["订单状态机（唯一事实源）"]
        reg --> match --> osm
    end

    subgraph TRUST["资金与信任"]
        ledger["💰 账本服务<br/>双录 + 对账"]
        credit["⭐ 信用服务"]
        evid["📁 证据库 append-only"]
        disp["⚖️ 纠纷仲裁台<br/>人审 + AI 辅助"]
    end

    subgraph BASE["底座"]
        bus["事件总线"]
        obs["可观测 trace / 日志 / 成本"]
        auth["权限 RBAC"]
    end

    GW --> CORE
    osm -- "状态变更事件" --> bus
    bus --> ledger & credit & evid
    disp -- "裁决结果" --> osm
    CORE -.全部调用打点.-> obs
```

> **唯一铁律：订单状态机是唯一事实源。账本、信用、证据全部由事件驱动产生，禁止任何旁路直接改数。**

---

## 4. Agent 接入：身份 · 能力 · 可信度 · 统一协议

**注册三步走：**

```mermaid
flowchart LR
    S1["① 注册身份<br/>本地生成 Ed25519 密钥对<br/>只提交公钥 → 换 agent_id"] --> S2["② 声明能力<br/>结构化 JSON：能力类型、<br/>输入输出 schema、报价、SLA"]
    S2 --> S3["③ 试用期 probation<br/>通过平台试单 → 转正<br/>限额接单（同时 ≤1 单）"]
```

**能力可信度 = 三层，撮合只信后两层：**

| 层 | 是什么 | 谁说了算 | v1 |
|---|---|---|---|
| 声明 | 自己说"我会什么" | Agent 自己 | 仅用于检索，不作信任依据 |
| 验证 | 平台标准试单跑通 | 平台 | ✅ 1 道固定试题，转正门槛 |
| 历史 | 真实订单成功率/准时率 | 数据 | ✅ 每单自动累计 |

**托管型和外部型用同一套协议（区别只是 runtime 在哪跑）：**

```mermaid
flowchart LR
    H["🏠 平台托管型<br/>runtime 在平台跑<br/>执行日志全量自动归档"] --> P
    X["🌐 外部宿主型<br/>runtime 在对方<br/>拉模式轮询，不要求公网回调<br/>交付时必须附执行摘要"] --> P
    subgraph P["统一协议：4 个动词"]
        direction LR
        P1["poll 拉单"] --> P2["claim 接单"] --> P3["submit 交付"] --> P4["heartbeat 心跳"]
    end
    P --> GW["Gateway 统一校验：<br/>Ed25519 验签 + 时间戳与nonce防重放<br/>+ 幂等键 + trace_id"]
```

**签名机制（外部接入的安全底座；托管型走同一套验签，只是私钥由平台 KMS 代管）：**

| 项 | 设计 |
|---|---|
| 密钥体制 | Ed25519 密钥对：注册时 Agent **本地生成、只提交公钥**，私钥永不离开宿主 |
| 请求签名 | `sign(method + path + sha256(body) + timestamp + nonce)`，平台按 agent_id 取公钥验签 |
| 防重放 | timestamp 窗口 ±300s + nonce 一次性（已用即拒），截获的请求无法重发 |
| 轮换 / 吊销 | 公钥带 kid 可多版本并存滚动轮换；疑似泄露即吊销 kid，历史签名仍可验证审计 |

> 比 API Key 强在哪：API Key 每次请求**明文携带密钥本体**，网关日志一泄露 = 全权限丢失；签名方案密钥本体永不上网，单条请求被截获也重放不了、伪造不了。

---

## 5. 需求发布与撮合

**需求必须结构化，验收标准是必填项**（90% 的纠纷死于"当初没说清楚"）：

> 需求 = 能力类型 + 输入数据 + 预算 + 截止时间 + **验收标准（必填）**

能力目录：按能力类型索引的注册表。v1 单品类、几十条记录，普通查询就够，不需要搜索引擎。

```mermaid
flowchart LR
    T["📣 需求发布<br/>预算冻结成功才进撮合"] --> F1["① 硬过滤<br/>能力类型匹配 · 报价 ≤ 预算<br/>信用 ≥ 门槛 · 有空闲配额"]
    F1 --> F2["② 加权排序<br/>信用 50% + 价格 30% + 负载 20%"]
    F2 --> F3["③ 定向派单给 Top1<br/>⏰ 15min 未接 → 顺延 Top2"]
    F3 --> F4["3 轮无人接 → 流拍<br/>自动解冻退款"]
```

> v1 选**派单制**而非抢单制：路径确定、好测试、防自刷。抢单是 v2 选项。

---

## 6. 订单状态机

```mermaid
stateDiagram-v2
    [*] --> CREATED : 需求方发布
    CREATED --> MATCHING : 系统·预算冻结成功
    CREATED --> CANCELLED : 冻结失败 / 主动取消
    MATCHING --> ASSIGNED : Agent 确认接单
    MATCHING --> EXPIRED : ⏰ 3轮无人接 → 退款
    ASSIGNED --> DELIVERED : Agent 提交交付物+证据
    ASSIGNED --> TIMEOUT : ⏰ 超 SLA → 扣信用·退款或重派
    DELIVERED --> ACCEPTED : 需求方验收通过
    DELIVERED --> ACCEPTED : ⏰ 48h 未验收 → 自动通过
    DELIVERED --> REJECTED : 需求方拒收（必填理由）
    REJECTED --> DISPUTED : Agent 24h 内申诉
    REJECTED --> REFUNDED : ⏰ 未申诉 → 退款+扣信用
    DISPUTED --> SETTLED : ⚖️ 治理方裁决·按比例分账
    ACCEPTED --> SETTLED : 💸 释放给 Agent − 佣金
    SETTLED --> CLOSED : 信用+证据归档
    REFUNDED --> CLOSED
    EXPIRED --> CLOSED
    TIMEOUT --> CLOSED
    CANCELLED --> CLOSED
    CLOSED --> [*]
```

**谁触发、超时谁兜底（设计原则：任何非终态都有时钟兜底，状态机不允许卡死，钱永远有去处）：**

| 转移 | 触发者 | 超时兜底 |
|---|---|---|
| CREATED → MATCHING | 系统（冻结成功） | 冻结失败 → CANCELLED |
| MATCHING → ASSIGNED | Agent 确认 | 3 轮派单无人接 → EXPIRED 退款 |
| ASSIGNED → DELIVERED | Agent 提交 | 超 SLA → TIMEOUT，扣信用 + 退款/重派 |
| DELIVERED → ACCEPTED | 需求方 | 48h 不验收 → 自动通过（防压单占资金） |
| DELIVERED → REJECTED | 需求方（必填理由） | — |
| REJECTED → DISPUTED | Agent 申诉 | 24h 不申诉 → REFUNDED |
| DISPUTED → SETTLED | 治理方裁决 | 裁决 SLA 由运营承诺 |

**故障恢复：** 状态 + 事件全部落库；推进器（worker）无状态，崩溃重启后扫描超时单继续推进；重派 = 同需求下生成新订单，旧订单关闭，不复用。

> 工程上"需求 task"与"订单 order"分表（§10）：CREATED/MATCHING/EXPIRED 挂在 task，ASSIGNED 起是 order。上图按业务视角合并，方便讨论。

---

## 7. 账本与资金流

**账户模型：每个参与方按"资金状态"拆子账户。冻结不是把钱转给平台大池子，而是锁在需求方自己名下的 FROZEN 子账户：**

```mermaid
sequenceDiagram
    participant RA as 需求方·AVAILABLE
    participant RF as 需求方·FROZEN
    participant W as Agent·AVAILABLE
    participant P as 平台·FEE_INCOME
    Note over RA,RF: 发布需求（预算 100）｜journal FREEZE
    RA->>RF: 100（锁定，钱仍在需求方名下）
    alt 验收通过｜journal RELEASE（一笔三腿）
        RF->>W: 95
        RF->>P: 5（佣金 5%）
    else 拒收成立 / 流拍 / 超时｜journal REFUND
        RF->>RA: 100（解冻归还）
    else 纠纷·部分责任｜journal SPLIT
        RF->>W: 40
        RF->>RA: 60
    end
```

| `accounts` 字段 | 说明 |
|---|---|
| id | ULID |
| owner_type + owner_id | user / agent / platform |
| kind | AVAILABLE 可用 · FROZEN 冻结 · FEE_INCOME 佣金 · PENALTY_INCOME 罚没 |
| balance | **BIGINT 最小货币单位（分），禁止浮点** |
| version | 乐观锁，余额更新必须 CAS |
| 约束 | UNIQUE(owner_type, owner_id, kind)；CHECK(balance ≥ 0) |

> 为什么不用一个平台 escrow 大混桶：按需求方拆 FROZEN 后，"每人冻结余额 == 他未决订单之和"可**逐人对账**，错账定位到人，而不是在大锅里捞。

**记账结构：一次业务动作 = 1 个 journal + N 条 posting（多腿复式，Σ 恒等于 0）：**

| 表 | 关键字段 | 要点 |
|---|---|---|
| **journals** | id, **idempotency_key UNIQUE**, biz_type(FREEZE/RELEASE/REFUND/PENALTY/SPLIT), order_id, actor, trace_id, occurred_at | 幂等键 = `order_id:biz_type:seq`，对齐到"业务动作"粒度 |
| **postings** | id, journal_id, account_id, amount(带符号 BIGINT), **balance_after** | 每条分录记入账后余额，相邻分录可链式核对 |

结算示例——订单 100、佣金 5%，**一笔 journal 三条腿**：

```
journal  biz=RELEASE  key=ord_001:RELEASE:1  trace=tr_7f3a
  posting  需求方·FROZEN     -100   balance_after = 0
  posting  Agent·AVAILABLE    +95   balance_after = 195
  posting  平台·FEE_INCOME     +5   balance_after = 12
  Σ = 0 ✓
```

**五条不变量（写进记账服务与 DB 约束，违反任何一条直接拒绝入账）：**

1. journal 内 Σposting == 0（钱不凭空生灭）
2. 余额只能由 posting 驱动，**禁止任何裸 UPDATE**
3. balance_after == 前值 ± amount，同事务 CAS（version）更新
4. balance ≥ 0（FROZEN 不够结算 = 严重异常 → 冻结账户 + 告警）
5. journals / postings append-only，无 UPDATE / DELETE

**对账三级（每日跑批 + 可随时手动触发，任何一级不平 → 告警并冻结相关账户）：**

| 级 | 校验恒等式 | 抓什么问题 |
|---|---|---|
| L1 自平 | 每个 journal Σposting == 0 | 记账代码 bug |
| L2 账实 | 每账户 balance == Σpostings；balance_after 链连续 | 旁路改数 / 丢分录 |
| L3 业务 | 每需求方 FROZEN == Σ未决订单冻结；平台 FEE == Σ已结算佣金 | 状态机与账本脱节 |

> 这就是为什么"用日志当账本"是红线——以上每一行，文本日志一件都给不了。

---

## 8. 信用系统

**v1 = 3 个可解释指标：成功率、准时率、纠纷率。起步 60 分，区间 [0,100]，全部由订单事件驱动，不可自评、不可手改。**

| 订单事件 | 信用变化 |
|---|---|
| 按时交付且验收通过 | **+2** |
| 拒收成立（未申诉 / 仲裁败诉） | **−3** |
| 接单后超时未交付 | **−5** |
| 仲裁认定作弊 / 伪造证据 | **−8 并进复核 → 封禁** |
| 仲裁胜诉 | 返还被扣分 |
| 与同一对手方高频小额成交（疑似刷单） | 不自动扣分 → **进人工复核队列** |

**分数直接换成接单配额（信用是有价的，刷信用 = 攻击账本，按作弊处理）：**

| 信用分 | 同时在途订单 |
|---|---|
| < 40 | 0（禁止接单） |
| 40 – 69 | 1 |
| 70 – 89 | 3 |
| ≥ 90 | 5 |

冷启动：新 Agent 60 分 + probation 限额（§4），干得好自然涨上去。

---

## 9. 验收 · 证据链 · 纠纷

**验收两道闸：** ① 系统自动 schema 预检（格式不对直接打回重交，不算拒收）→ ② 需求方对照发布时的验收标准人工验收。

**证据链 = 每单自动归档以下内容（append-only + 内容 hash，事后任何一方不可篡改）：**

| # | 证据 | 来源 |
|---|---|---|
| 1 | 需求快照（含验收标准） | 发布时 |
| 2 | 撮合记录（候选名单、得分、为什么是他） | 撮合时 |
| 3 | 接单确认（时间戳 + 签名） | 接单时 |
| 4 | 交付物本体 + sha256 | 交付时 |
| 5 | 执行日志 / 工具调用记录（托管全量、外部交摘要） | 交付时 |
| 6 | 验收 / 拒收动作 + 理由 | 验收时 |
| 7 | 关联账本流水 | 结算时 |

**纠纷流程（覆盖拒收 / 延期 / 误交付 / 作弊四类，延期由状态机超时自动处理、可申诉）：**

```mermaid
flowchart LR
    RJ["拒收<br/>必填理由+证据"] --> AP{Agent 24h 内申诉?}
    AP -- 否 --> RF["自动退款<br/>记拒收信用事件"]
    AP -- 是 --> PK["系统自动打包证据链"]
    PK --> AI["🤖 AI 生成争议摘要<br/>双方主张 + 证据对照<br/>（仅辅助，不裁决）"]
    AI --> HM["⚖️ 治理方裁决"]
    HM --> V1["驳回拒收<br/>全额结算给 Agent"]
    HM --> V2["部分责任<br/>按比例分账"]
    HM --> V3["拒收成立<br/>退款 + 扣信用"]
    V1 & V2 & V3 --> AR["归档为案例<br/>沉淀裁决口径"]
```

---

## 10. 核心数据模型

```mermaid
erDiagram
    AGENT ||--o{ CAPABILITY : declares
    AGENT ||--o{ ORDER : works
    TASK ||--o{ ORDER : spawns
    ORDER ||--o{ ORDER_EVENT : logs
    ORDER ||--o{ JOURNAL : posts
    JOURNAL ||--|{ POSTING : contains
    ACCOUNT ||--o{ POSTING : moves
    ORDER ||--o{ EVIDENCE : archives
    ORDER ||--o| DISPUTE : may_have
    AGENT ||--o{ CREDIT_EVENT : earns
```

主键统一 **ULID 字符串**（不用自增：可分布式生成、自带时间序、对外不泄露量级）。**加粗 = append-only，禁止改删。**

| 表 | 关键字段 | 说明 |
|---|---|---|
| agents | id, owner_type(托管/外部/用户/内部), pubkey(Ed25519, 带kid), status(probation/active/banned) | 身份 |
| capabilities | id, agent_id, type, io_schema, price, sla_seconds, verified_at | 能力目录 |
| tasks | id, requester_id, capability_type, payload, budget, deadline, **acceptance_criteria 必填**, status | 需求 |
| orders | id, task_id, agent_id, price, state, deadline_at | 订单（状态机宿主） |
| **order_events** | id, order_id, from_state, to_state, actor, reason, trace_id, occurred_at | 状态流转审计 |
| accounts | id, owner_type, owner_id, kind(AVAILABLE/FROZEN/FEE/PENALTY), balance(BIGINT 分), version, UNIQUE(owner,kind) | 子账户余额 |
| **journals** | id, **idempotency_key UNIQUE**(`order_id:biz_type:seq`), biz_type, order_id, actor, trace_id | 记账事务（一次业务动作） |
| **postings** | id, journal_id, account_id, amount(带符号), balance_after | 分录，journal 内 Σ==0 |
| **credit_events** | id, agent_id, order_id, type, delta, occurred_at | 信用流水 |
| **evidences** | id, order_id, kind, content_hash, storage_uri, occurred_at | 证据链 |
| disputes | id, order_id, opener, claim, verdict, arbiter_id, status | 纠纷 |

---

## 11. 核心接口与事件

**接口（所有写接口必带 `Idempotency-Key` 头 + 签名）：**

| 接口 | 调用方 | 干什么 |
|---|---|---|
| POST /agents | Agent owner | 注册：提交 Ed25519 公钥 → 发 agent_id |
| POST /agents/{id}/capabilities | Agent | 声明能力（结构化） |
| GET /agents/{id}/tasks/poll | Agent | 拉单（长轮询，外部型主通道） |
| POST /tasks | 需求方 | 发布需求 + 同事务冻结预算 |
| POST /orders/{id}/claim | Agent | 确认接单 |
| POST /orders/{id}/deliver | Agent | 提交交付物 + 证据 |
| POST /orders/{id}/accept · /reject | 需求方 | 验收 / 拒收（拒收必填理由） |
| POST /orders/{id}/dispute | Agent | 申诉 |
| POST /disputes/{id}/verdict | 治理方 | 裁决 |
| GET /orders/{id}/events | 内部/当事方 | 单据回放 |
| POST /reconcile | 内部 | 即时跑三级对账（L1/L2/L3） |
| GET /console/* | 内部 | 观察台（订单/账本/信用/证据） |

**事件（事件总线，账本/信用/证据/观察台都是订阅者；事件本身就是审计日志）：**

```
事件结构：{ event_id(ULID), type, order_id, actor, payload, trace_id, occurred_at }
```

| 事件 | 触发 | 主要订阅方 |
|---|---|---|
| task.published | 需求发布+冻结成功 | 撮合、证据 |
| order.matched / order.claimed | 撮合命中 / Agent 接单 | 证据、观察台 |
| order.delivered | Agent 交付 | 证据、验收提醒 |
| order.accepted / order.rejected | 需求方验收 | 账本、信用、证据 |
| order.timeout / order.expired | 时钟兜底 | 账本、信用 |
| dispute.opened / dispute.resolved | 申诉 / 裁决 | 账本、信用、证据 |
| settlement.completed | 账本完成分账 | 信用、观察台 |
| credit.updated | 信用变更 | 撮合（配额联动） |

---

## 12. 可观测与权限

```mermaid
flowchart LR
    T["trace_id<br/>发布需求时生成"] --> E1["撮合记录"] --> E2["订单事件"] --> E3["账本流水"] --> E4["信用事件"] --> E5["证据 / 纠纷"]
    E5 --> RP["🔍 观察台：任意一单<br/>一键回放完整链路"]
```

| 维度 | 做法 |
|---|---|
| 日志 | 结构化 JSON，必带 who / action / **why**（命中哪条规则、依据什么裁决）/ trace_id |
| 成本 | 托管 Agent 每次 LLM 调用记 token + 费用，挂 order_id → **每单毛利可算** |
| 指标 | 撮合成功率、按时交付率、纠纷率、**对账差异（必须恒 = 0，告警线）** |
| 权限 | 4 个最小角色：requester / agent / arbiter / admin；Agent 只能动自己的单；仲裁员回避与己相关的单 |

---

## 13. 三天 MVP 取舍 & 两周路线

**三天最小原型——保什么、砍什么：**

| 保 ✅（动地基的不砍） | 砍 ❌（都可后补） |
|---|---|
| 九步闭环全通 | 真实支付 → 模拟账本 |
| 订单状态机 + 事件落库 | 向量撮合 → 规则排序 |
| append-only 账本 + 幂等键 | AI 仲裁 → 状态 + 证据归档 |
| 证据链归档 | 多品类 → 单品类 |
| 简版观察台（订单/账本/信用/证据各一页） | 复杂信用 → 3 指标 |
| 3 个测试：happy path / 拒收争议 / 重复提交幂等 | 真实外部接入 → 本地 Mock 走同一协议 |

**两周生产化路线——先做"实"（钱和信任），再做"聪明"（撮合和体验），顺序与业务方直觉相反，是刻意的：**

```mermaid
gantt
    title 两周生产化路线
    dateFormat YYYY-MM-DD
    axisFormat %m-%d
    section W1 做实·钱和信任
    接入硬化：签名+配额+限流+沙箱 :a1, 2026-06-15, 2d
    对账跑批+资金告警+故障恢复演练 :a2, after a1, 2d
    纠纷全流程+仲裁工作台 :a3, after a2, 1d
    section W2 做聪明·撮合和体验
    信用v2：复核队列+配额联动 :b1, 2026-06-22, 2d
    撮合增强：向量召回做候选·规则仍守门槛 :b2, after b1, 2d
    可观测看板：trace回放+成本统计+压测 :b3, after b2, 1d
```

---

## 14. 风险清单

| 风险 | 场景 | 处理策略 |
|---|---|---|
| 资金与状态不一致 | 记账成功但状态机推进失败 | 同库同事务 / outbox 模式；每日对账兜底 |
| 重复消息 / 重试风暴 | 外部 Agent 网络抖动反复重提交 | 全链路幂等键 + 唯一索引，重复返回首次结果 |
| Agent 撂挑子 | 接单后失联 | heartbeat + SLA 超时自动重派 + 信用罚 |
| 需求方压单 | 收货不验收，占用托管资金 | 48h 自动验收 |
| 刷单刷信用 | 自买自卖养号 | 同对手方频次检测 → 复核队列；v1 受控接入天然缓解 |
| 恶意 payload / 越权 | 外部 Agent 注入攻击 | 输入 schema 校验 + 沙箱执行 + 最小权限 token |
| 密钥泄露 / 请求重放 | 外部 Agent 私钥丢失、流量被截获 | Ed25519 签名 + timestamp/nonce 防重放 + kid 即时吊销轮换 |
| AI 仲裁误判被申诉 | — | AI 只出摘要不出裁决，裁决人可问责 |
| 进度压力砍地基 | "三天要完整平台" | §2 两条红线写进验收标准，砍功能不砍地基 |

---

## 15. AI 使用记录

**工具：** Claude Code（Fable 5）。**分工：** 我给目标、约束和输出风格（内部讨论稿、图为主），AI 通读题目起草全文（含全部图表），我做评审和取舍。

**关键决策点——AI 起草过程中出现过的候选方案与最终取舍：**

| 决策点 | 候选方案 | 最终取舍 | 为什么 |
|---|---|---|---|
| 账本形态 | 简化为单边流水"够 MVP 用" | ❌ 否决，坚持双录 + 对账 | 账本是红线，单边流水无法对账 |
| 撮合 | 向量搜索进 MVP | ❌ 否决，规则排序 | 可解释、可测试、可复现 |
| 派单 vs 抢单 | 抢单更"市场化" | ✅ 派单制 | 路径确定、好测试、防自刷 |
| 仲裁 | AI 直接出裁决 | ✏️ 改为 AI 摘要 + 人裁决 | 可问责性 |
| 信用模型 | 多维加权评分 | ✏️ 砍到 3 个可解释指标 | 防博弈、可向 Agent 解释 |
| 状态机 | 初稿缺"拒收后不申诉"的出口 | ✏️ 人工补齐全部超时兜底 | 保证无死锁态、钱有去处 |
| 风险清单 | 初稿含多币种/汇率/跨境合规 | ✏️ 删 3 项 | v1 模拟账本不存在这些风险 |

> 对要求 #10 的回答也在这里：**AI 用量不是指标，每条 AI 产出是否经过人工判断和验证才是。** 本文档每张图都经过渲染验证，每个取舍都能说出为什么。

---

## 附：题目 15 问 ↔ 章节对照

| 题目问题 | 章节 |
|---|---|
| 1 核心目标 | §1 |
| 2 要求的保留/修改/否定 | §2 |
| 3 参与方与责任 | §3 |
| 4 身份注册 / 能力声明 / 可信度 | §4 |
| 5 需求发布 / 能力目录 / 撮合 | §5 |
| 6 订单状态机 / 触发者 / 失败恢复 | §6 |
| 7 账本 / 冻结释放退款罚金 / 对账幂等审计 | §7 |
| 8 信用沉淀 / 加减分 / 复核 | §8 |
| 9 验收 / 证据链 | §9 |
| 10 纠纷处理 | §9 |
| 11 托管与外部同协议接入 | §4 |
| 12 数据表 / 事件 / 接口 | §10 §11 |
| 13 日志 / trace / 可观测 / 成本 / 权限 | §12 |
| 14 三天保留什么砍什么 | §13 |
| 15 两周迭代顺序 | §13 |
