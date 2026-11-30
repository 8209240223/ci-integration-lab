# 校园卡结算系统 · 集成测试与持续集成实验

一个**真的能跑起来**的小系统，用来演示软件测试课里最容易讲成空话的那部分：
**Mock → 手写桩 → 真实依赖集成**这三层到底在验什么、各自验不了什么，以及为什么必须把它们按不同频率挂到 CI 上。

系统本身是「校园卡结算」：学生/教师/普通三种身份、折扣与满减、余额扣减、交易流水落库、外部支付网关扣款。
拆成四个真实模块，不是一个大文件：

- `src/card/` —— 业务编排（算价顺序、余额检查、异常处理）
- `src/pricing/` —— 折扣算法（纯函数，零依赖）
- `src/account/` —— 账户仓储（SQLite，真事务真约束）
- `src/gateway/` —— 支付网关 HTTP 客户端（真发请求）
- `stub/` —— 手写桩（内存版，但接口签名与真货完全一致）
- `fake_services/` —— 真实依赖：一个 Flask 支付网关 + 一个会真的 `subprocess` 启动它的启动器

---

## 一、这个实验在演示什么

### 1. 三阶段模型：Mock → 桩 → 真实依赖

课件里把「用替身」和「用真货」分成两个阶段，本仓库把中间的「手写桩」单独拎出来，是因为它是**最容易被跳过、又最有用**的一层：

- **Mock（阶段 1）**：在测试代码里临时造一个假对象，只关心「我被调了什么、参数对不对」。
  它**不维护状态**——你没法问 Mock「付完款之后余额是多少」，因为它根本没有余额。
- **手写桩（阶段 2）**：一个正式的、可复用的假实现，**签名和真货一模一样**，**而且有状态**。
  它能回答「付完款余额真的变了吗」，也能验证「业务层和仓储/网关之间到底接不接得上」。
- **真实依赖（阶段 3）**：真进程、真 HTTP、真 SQL。这一层才验得了**协议层**的东西：字段名、状态码、序列化、超时、唯一索引、事务回滚。

三层的分界不是「测试写得好不好」，而是**「假的东西能假到什么程度」**。每一层往下走，「假」的成分减少，「真实」的成分增加，能发现的问题类型也随之变化。

### 2. 真实依赖集成测试的五条设计原则

课件给出的五条，这个仓库逐条落地了：

1. **环境真实性**——`fake_services/launcher.py` 用 `subprocess` 真的起一个 Flask 进程，监听 `127.0.0.1` 的随机端口，测试通过 HTTP 打过去。不是 `TestClient`，不是进程内调用。端口由子进程自己绑定后写进文件，父进程轮询——避免抢端口。
2. **数据一致性**——测试数据带真实约束：`card_no` 是 `S2024001` 这种格式，初始余额是真实的「分」，流水表有外键指向账户表。跑之前不会因为「插不进去」而失败。
3. **场景完整性**——`tests/e2e/` 跑的是完整链路：下单 → 算折后价 → 查余额 → 真 HTTP 扣款 → 本地扣余额 → 写流水 → **直接查 SQLite 原始行**确认落库。
4. **隔离性**——每个用例一个独立的 `tmp_path` 数据库文件，用完自动删；服务进程是 session 级复用的（它本身无状态），但数据库绝不共享。`tests/integration_real/test_sqlite_repo.py::TestPersistence` 专门验「重连后数据还在」，反过来证明前一个用例的库确实是独立的。
5. **可验证性**——每个断言都指向一个具体位置：余额查 `accounts.balance_cents`，流水查 `ledger` 表，网关是否被调用查它自己的 `/api/v1/_stats` 计数接口。没有「跑一遍看一眼」的用例。

### 3. 持续集成：尽早、频繁、分层

CI 的价值不在于「有个机器人帮你跑测试」，而在于**把集成从「阶段性大动作」变成「高频小动作」**。
本仓库的 workflow 用 `needs` 把四个层次串成一条链，每一层的耗时和失败概率都不同：

- `unit` 最快（0.1 秒级），跑 3 个 Python 版本；
- `stub-integration` 次之（0.1 秒级），依赖 `unit`；
- `real-integration` 要起进程、建库（3 秒级），依赖 `stub-integration`；
- `e2e` 最慢（1 秒级），依赖 `real-integration`。

顺序不能反过来：**前面的层挂了，后面的层跑了也是浪费**。这就是「分层频率」在流水线上的直接体现——不是所有测试都值得在每次提交时跑，但**该跑的那一层不能省**。

---

## 二、本地怎么跑

### 0. 准备环境

```bash
cd ci_integration_lab

# 建虚拟环境（Windows Git Bash 下路径是 .venv/bin，不是 .venv/Scripts）
python -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

> 如果你的 `python` 是系统 Python 且受 PEP 668 保护（会报 `externally-managed-environment`），**必须**用上面的 venv，不要加 `--break-system-packages`。

### 1. 四个阶段分别跑

```bash
# 阶段 1：单元测试（Mock 隔离，毫秒级）
./.venv/bin/python -m pytest tests/unit -q

# 阶段 2：手写桩集成（内存版，毫秒级）
./.venv/bin/python -m pytest tests/integration_stub -q

# 阶段 3：真实依赖集成（真起 Flask + 真 SQLite）
./.venv/bin/python -m pytest tests/integration_real -q

# e2e：完整业务链路
./.venv/bin/python -m pytest tests/e2e -q
```

### 2. 一次跑完（会看到那个坑）

```bash
./.venv/bin/python -m pytest -q
```

默认配置下，`tests/integration_real` 会有 **1 个失败**，这是**故意留的**，见第四节。

### 3. 让那个坑通过

```bash
# Linux / macOS / Git Bash
FIX_CONTRACT=1 ./.venv/bin/python -m pytest -q

# Windows PowerShell
$env:FIX_CONTRACT="1"; ./.venv/bin/python -m pytest -q

# Windows CMD
set FIX_CONTRACT=1 && ./.venv/bin/python -m pytest -q
```

设了之后全绿。

### 4. 单独看某个用例

```bash
# 只跑那个坑
./.venv/bin/python -m pytest tests/integration_real/test_gateway_contract.py -q -k txn_id -v

# 看真实网关的原始响应（手工验证）
./.venv/bin/python -m fake_services.run_gateway --port 18080 --port-file /tmp/gw.port &
curl -s http://127.0.0.1:18080/healthz
curl -s -X POST http://127.0.0.1:18080/api/v1/charges \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: manual-1" \
  -d '{"card_no":"S2024001","amount_cents":8500,"merchant":"食堂"}'
```

---

## 三、四个阶段分别验什么、验不了什么

1. **单元测试（`tests/unit`，33 个用例）**
   验：折扣算法的每一个分支（9 折/8 折/原价、满减门槛、先折后减的顺序、最低 1 分兜底、上限 500000 分、非整数入参）、余额不足时**不会**调网关、网关拒付时**不会**记流水。
   验不了：真实网关的字段名、SQL 会不会因约束失败、桩和真货的签名是否真的一致（Mock 对任何调用都照单全收）。

2. **手写桩集成（`tests/integration_stub`，17 个用例）**
   验：业务层与仓储/网关**能不能接上**（`isinstance(x, Protocol)` 直接检查）、**有状态**的行为（付完款再查一次余额，真的少了）、幂等重放不重复扣款、网关故障时余额不动。
   验不了：真实 HTTP 传输、JSON 序列化、真实数据库的唯一索引/事务/约束、真实超时。

3. **真实依赖集成（`tests/integration_real`，29 个用例）**
   验：真进程真的活着（`subprocess.poll()` 为 `None`）、线上 JSON 的**确切字段名**、402/500/400 状态码的分支、地址配错时抛 `GatewayUnavailableError`、服务端慢时抛超时、**API 改版（字段改名、金额变字符串）能被抓到**、SQL 的 `CHECK`/`UNIQUE`/外键真的生效、事务中途失败会回滚、重连后数据还在。
   验不了：完整业务语义（比如「充值后再消费，流水累加是否等于余额」）、并发冲突、真实第三方支付。

4. **端到端（`tests/e2e`，8 个用例）**
   验：从下单到落库的**每一个环节**、三种身份三个价、余额不足时网关计数不增加、冻结卡在调网关**之前**就被拦住、流水累加恒等于余额（账务系统核心不变式）。
   验不了：分支覆盖（端到端只跑主干）、性能、并发。

> 补充一条边界：**e2e 故意不断言 `txn_id`**。
> 字段名对不对属于「客户端与网关的契约」，归阶段 3 管；
> e2e 只管业务链路走没走通。分层边界要守住，否则一个字段名问题会让三层一起红，定位反而更难。

---

## 四、故意埋的坑：只有阶段 3 能抓到

### 坑在哪

`src/gateway/http_gateway.py` 里这一行：

```python
_TXN_FIELD = "txn_id" if os.environ.get("FIX_CONTRACT") == "1" else "transaction_id"
```

真实网关（`fake_services/payment_gateway.py`）返回的字段名是 **`txn_id`**，
客户端却按一份过时的接口文档去读 **`transaction_id`**，取不到就退回空字符串。

### 为什么只有阶段 3 能抓到

1. **单元测试抓不到**：它用的是 `Mock(spec=PaymentGateway)`，`charge` 直接返回一个 `ChargeResult` 对象。`ChargeResult` 是 dataclass，`txn_id` 字段一定存在，只是值是 `"MOCK-TXN-1"`——看起来完全正常。
2. **桩测试抓不到**：`StubGateway.charge` 也直接返回 `ChargeResult` 对象，压根不经过 JSON。**没有序列化，就不存在「字段名写错」这回事**。
3. **只有真实 HTTP 才会暴露**：网关把 `{"txn_id": "TXN-..."}` 序列化成 JSON 发过来，客户端按 `transaction_id` 去取，取到 `None`，转成 `""`。**扣款成功、金额正确、余额正确、`payment_id` 也有**——所有业务断言都通过，只有一个字段悄悄丢了。

这正是课件里说的「**Mock 越彻底，集成时暴露的接口问题可能越多**」：桩和 Mock 越理想，越会掩盖真实接口的细节。

### 怎么复现

```bash
# 默认配置：应当看到 1 failed
./.venv/bin/python -m pytest tests/integration_real -q

# 输出（节选）
# FAILED tests/integration_real/test_gateway_contract.py::TestClientParsesRealResponse::test_txn_id_field_is_not_lossy
# 1 failed, 28 passed
```

失败信息本身就把原因写清楚了：

```
AssertionError: 客户端没取到网关的清算流水号。
真实网关返回的字段名是 txn_id，而客户端读的是 transaction_id。
这属于「接口契约漂移」，只有真实依赖集成测试能发现。
修复：设置环境变量 FIX_CONTRACT=1 后重跑。
```

### 怎么修

**方式一（实验用）：环境变量**

```bash
FIX_CONTRACT=1 ./.venv/bin/python -m pytest tests/integration_real -q
# 29 passed
```

**方式二（真实项目该这么做）：直接改代码**

把 `_TXN_FIELD` 那行改成：

```python
_TXN_FIELD = "txn_id"
```

并删掉对 `FIX_CONTRACT` 的依赖。**实验里保留环境变量开关，只是为了让你能在一个仓库里同时演示「坏」和「好」两种状态**；生产代码不该有这种东西。

### 顺带抓到的第二个问题

这个坑是「故意埋的」。但在搭这个仓库的过程中，e2e 层还**真的抓到了一个非故意的缺陷**：

`CampusCardService.pay` 最初的顺序是「查余额 → 调网关 → 写本地账」，
**冻结卡没有在调网关之前检查**。结果：卡被冻结时，钱先在网关扣掉了，本地记账才失败，只能抛 `PaymentReconciliationRequired` 等人工对账。

这个缺陷**阶段 2 的桩测试没发现**（当时的桩测试没覆盖冻结卡场景），
是 e2e 的 `test_frozen_card_blocks_whole_flow` 抓到的。
修复方式：在 `pay` 开头、调网关之前就检查 `account.status != "active"`。

这件事本身就是对「为什么要做多层测试」的最好注解：**每一层都有它看不见的角落**。

---

## 五、GitHub Actions 的 job 结构

```
unit (py3.10 / 3.11 / 3.12)   ← 矩阵，最快，最先跑
  └─ stub-integration         ← 依赖 unit
       └─ real-integration    ← 依赖 stub-integration，真起 Flask + 真 SQLite
            └─ e2e            ← 依赖 real-integration，完整链路

contract-drift-demo (期望失败，退出码反转)  ← 依赖 unit，独立分支
```

### 和课件 CI 的对应关系

1. **`needs` 链 = 「分层频率」**。课件说「持续集成的核心是每次提交都自动触发构建+测试」，但没说的是「不是所有测试都该在每次提交时跑」。本仓库用 `needs` 把快慢分开：单元测试挂了，后面的层根本不会启动——**省机器，也省你自己的等待时间**。
2. **`concurrency` = 「尽早频繁集成」的配套**。同一分支连推两次，第一次的构建会被取消（`cancel-in-progress: true`），因为旧提交的结论已经没有意义了。
3. **`timeout-minutes` = 「不能让一个卡死的集成测试拖住整条流水线」**。真实服务最典型的故障就是「进程起来了但不响应」，没有超时保护的话 CI 会一直挂着。
4. **`contract-drift-demo` = 「测试也要被测」**。这个 job 期望 real 层**失败**，所以它把 pytest 的退出码反转了：坑如期出现时它是绿的，坑被无意修掉时它会红并提醒更新 README。**这样主流水线不会因为一个教学用的红叉长期挂着。**
5. **`real-integration` / `e2e` 里设了 `FIX_CONTRACT=1`**。CI 的任务是「守住能过的那条线」；坑本身由 `contract-drift-demo` 专门演示。**默认绿、演示红**，一眼就能看出哪个是正常状态、哪个是缺陷。

### 为什么不用 Postgres service

本机 `docker` 命令不可用（`command not found`），无法确认 Docker 是否可用。
按「不确定就走纯 Python 方案」的原则，本仓库用 **SQLite 文件**作为真实数据库。
SQLite 同样是「真数据库」：有真事务、真约束、真唯一索引、真文件持久化——
阶段 3 要验的那些东西（`CHECK` 会不会拦、`UNIQUE` 会不会冲突、事务会不会回滚）它全都有。

换成 Postgres 只需要改 `src/account/sqlite_repo.py` 一个文件，仓储接口（`contracts.AccountRepository`）不用动——这也是分层的收益之一。

---

## 六、已知局限

1. **没有接真实第三方支付**。`fake_services/payment_gateway.py` 是本地 Flask 服务，不是支付宝/微信。它模拟了「扣款、幂等重放、限额拒付、内部错误」这几种行为，但**没有真实的风控、对账文件、退款流程**。
2. **没有测并发冲突**。SQLite 用了 `BEGIN IMMEDIATE` 和条件更新（`WHERE balance_cents >= ?`），设计上是并发安全的，但**没有写并发用例去真的压**。课件里「读-改-写不是原子操作」那个例子，在本仓库是**设计上避开了**，不是**测试证明了不存在**。
3. **「先扣网关、再扣余额」这个顺序有真实风险**。最坏情况是网关扣款成功、本地记账失败，此时只能抛 `PaymentReconciliationRequired` 等人工对账。生产系统应该用「先冻结额度 → 扣款 → 结算」的两阶段方案，本仓库为了把三层测试讲清楚做了简化。
4. **`FIX_CONTRACT` 环境变量是实验专用的**。真实项目不该用环境变量切换契约行为，那会让「测试跑的是哪套代码」变得不可知。这里保留它只是为了在一个仓库里同时演示两种状态。
5. **没有测性能**。`tests/integration_real` 里有个 `merchant="SLOW"` 的钩子只用来触发超时，不构成性能测试。
6. **服务进程是 session 级复用的**。这加快了阶段 3 的速度，但也意味着「服务进程在测试中途崩溃」这种场景没有被覆盖——真实项目应该加一个「服务挂了之后测试能不能正确报错」的用例。

---

## 七、项目结构

```
ci_integration_lab/
├─ .github/workflows/ci.yml
├─ src/
│  ├─ contracts.py          数据结构 + 两个依赖 Protocol
│  ├─ pricing/discounts.py  折扣算法（纯函数）
│  ├─ account/sqlite_repo.py  SQLite 仓储
│  ├─ gateway/http_gateway.py  HTTP 客户端（坑在这里）
│  └─ card/service.py       业务编排
├─ stub/
│  ├─ stub_gateway.py       有状态的内存网关
│  └─ stub_repo.py          有状态的内存仓储
├─ fake_services/
│  ├─ payment_gateway.py    真 Flask 网关
│  ├─ run_gateway.py        命令行启动入口
│  └─ launcher.py           subprocess 启动 + 健康检查 + 清理
├─ tests/
│  ├─ conftest.py           Mock / 桩 / 真实 三套夹具
│  ├─ unit/                 阶段 1
│  ├─ integration_stub/     阶段 2
│  ├─ integration_real/     阶段 3
│  └─ e2e/                  端到端
├─ pytest.ini
├─ requirements.txt
└─ README.md
```
