# datahub —— data-hub-svc 可运行实现（R3.3）

把 B05 的内存替身换成真 PostgreSQL，并补上「代码发出的事件必须符合契约」这道守护。

## 为什么需要这一层

R3.3 之前，9 个服务只有 `packages/contracts/` 里的纸面契约，**零实现**——没有 HTTP 层、
没有数据库驱动。`ingest` / `features` / `lifecycle` 是纯内存库级模块，`skeleton` 用内存
store 替身。接真库的过程暴露了五类此前不可见的问题：

| # | 问题 | 处置 |
|---|---|---|
| 1 | §16.4 事件信封（10 字段）+ 审计哈希链在库里无处可放；001 的 `audit_event` 是 §8.3 的 actor/action 审计，与信封零字段交集 | migration 003 新增 `domain_event` + `domain_event_chain_head`，`audit_event` 语义不变 |
| 2 | `quality_rule` 缺 `expression` 与 `scope` 两列（§7.1 明确按 `rule_id, level, expression, scope, message` 存储），规则无法执行、无法按项目/材料体系过滤 | 003 补列并把 `code`/`description` 更名为 `rule_id`/`message` |
| 3 | `qc_reject` / `qc_review_queue` 在 001 中不存在（B05 的两处内存替身表） | 003 新增，`qc_reject` 追加写 |
| 4 | 8 处运行时契约违规（7 处 payload/ID 不合规 + `DataRejected` 从不发出） | 改代码对齐契约，并新增契约守护测试 |
| 5 | 规则集指纹依赖元组顺序，落表后行序不保证 → 同一份规则集重载算出不同版本，「规则版本随快照冻结」失效 | `_fingerprint` 改为按 `rule_id` 排序后计算 |

## 模块

| 文件 | 职责 |
|---|---|
| `mapping.py` | 表列映射与行转换（纯函数）。行键名与 DDL 列名逐字对齐，拦未知列与缺必填；jsonb / text[] / numeric 分别处理，numeric 走 `Decimal` 不走二进制浮点 |
| `events.py` | §16.4 信封构造 + **运行时 payload 契约校验**。复用 `packages/contracts/tools/validate.py` 的 schema 子集实现，违约即抛 `ContractViolation`，不进库 |
| `pg_store.py` | PostgreSQL 存储适配层。`SET ROLE` + `SET app.tenant_id` 设 RLS 上下文；`emit` 用 `pg_advisory_xact_lock` 串行化哈希链；psycopg 为**可选**依赖 |
| `rule_repo.py` | `quality_rule` 落表：规则集 ↔ 表行；保存时不物理删除，消失的规则置 `enabled=false`（历史快照仍可复现）；`freeze_scope()` 生成快照冻结元数据 |
| `service.py` | 标准库 `http.server` 的三个操作，对齐 `openapi/data-hub-svc.json`；R3.6 增加两个血缘只读端点（`GET /lineage/{type}/{id}/trace`、`GET /lineage/audit/{model_version}`，与 `/healthz` 同级的契约外扩展） |
| `lineage.py` | §7.3 血缘：事件消费式写边 + 双向 BFS 遍历 + 溯源完整率审计（R3.6） |
| `constraint_pool.py` | T0 约束库候选池**写入端**（R3.14）：`x_to_formula` 生产反变换 / `generate_candidates` 约束边界 + blocking 规则确定性重建 / `ConstraintPoolWriter` 幂等落 `doe_design.params_json` |
| `test_datahub.py` | 57 项：映射 / 信封 / 落表 / 假连接驱动的 pg_store / HTTP 契约层 / **骨架事件契约守护** |
| `test_lineage.py` | 40 项：推导规则 / 幂等去重 / 双向遍历（含环安全） / 审计 / 服务接线 / 血缘 HTTP 端点 |
| `test_constraint_pool.py` | 17 项：公式互逆 / 规则过滤 / 确定性 / 内容版本 / 幂等与冲突 / 读写对齐（R3.14） |

## 依赖方向

```
datahub ──→ ingest（规则与 QC 单一来源）
        ──→ prediction.featurize（纯函数：FormulaSpec → x；写入端取逆口径）
        ──→ packages/contracts/tools（只读复用校验器）
```

不反向依赖 `skeleton` / `lifecycle`。骨架的契约合规由 `test_datahub.py` 的
`TestSkeletonEventsMatchContracts` 守护（测试期依赖，不是运行期依赖）。

## 关键立场

**RLS 不做应用层过滤。** 租户隔离由 `app.tenant_id` + FORCE ROW LEVEL SECURITY 在
数据库侧强制（§18.3）。`pg_store` 只负责设置上下文；查询里显式带 `tenant_id = %s`
只是为了让断言失败时能定位，**不是安全边界**——应用层再过滤一遍会掩盖策略失效。

**契约是权威，代码向它对齐。** R3.3 把 `SK-001` / `MV-001` / `DATA-xxxxxxxx` 全部改为
契约 pattern（`M-v<major>.<minor>.<patch>` / `SNP-YYYYMMDD-xxxxxxxx`），骨架与生命周期
共用同一版本号空间。`PostgresStore.emit` 在写库前硬校验 payload 与信封，违约抛错。

**负结果一等数据。** 导入级阻断发 `ImportRowRejected`（R3.3 补录的契约事件），明细落
`qc_reject`（追加写，修正后重导入以新批次追加，原始阻断行不删改）；实验级拒收发
`DataRejected`。两者维度不同，不可互换。

**血缘由事件推导，不由业务方手工记（R3.6）。** §7.3 口径：`lineage_edge` 写权限归
data-hub-svc，边在事件消费时自动追加。边方向 = **下游消费者 → 上游来源**
（`src consumed dst`），于是正向溯源沿 `src→dst`、反向影响面沿 `dst→src`。
推导规则（`lineage.DERIVATIONS`）只消费契约 payload 里真实存在的字段：

| 事件（publisher） | 推导出的边 |
|---|---|
| `ModelTrained`（model-lifecycle-svc） | model → snapshot `trained_on`；model → feature_set `featurized_by` |
| `FormulaVersionCreated`（data-hub-svc） | formula_version → formula `version_of` |
| `ExperimentCompleted`（experiment-svc） | experiment → formula_version `executed_on` |
| `DataAccepted`（data-hub-svc） | snapshot → experiment `accepted_from` |
| `RecommendationIssued`（active-learning-svc） | recommendation_batch → model `recommended_by` |

`DatasetSnapshotFrozen` 的 payload 只带快照 id 不带来源行清单，来源关系只有冻结现场
知道——由 `record_snapshot_sources()` 在冻结时补录 `snapshot → formula_version
derived_from`，是「事件推导 + 写服务补录」的混合路径。

**溯源完整率**（验收硬指标）：`LineageWriter.audit(model_version)` 核对 §8.4 证据链
的模型段三边（`featurized_by` / `trained_on` / `derived_from`），缺一段即 incomplete，
`complete` 计数即完整率分子。

## T0 约束库候选池写入端（R3.14）

读侧 `active_learning.surrogate.DbPoolReader` 消费 `doe:{code}` →
`doe_design.params_json["candidates"]`；此前只有 demo 装配器直接写该行，
本模块补生产写入端口：

| 接口 | 口径 |
|---|---|
| `x_to_formula(x, material_ids=…)` | FS-v1.0 八维 → 契约 FormulaSpec 的严格逆；物料身份显式传入（不猜），post_cure 只接受 0/150 二值 |
| `generate_candidates(spec, rule_set=None)` | 约束边界 + 落表 blocking 向量谓词的 LHS 分层确定性重建；uuid5 稳定 id；命中规则的剔除计数留痕；不接触 measured / test_result |
| `ConstraintPoolWriter(store).rebuild(project_id=…, spec=…)` | 写前过 `mapping.build_insert` pg 列口径；按 code 幂等（同内容重放返回原行，异内容 `PoolConflict`）；T0 不可变 |

落表元数据：`constraint_set_version`（来自 `RuleSet.version`）、内容寻址
`pool_version`、`candidate_count`、`source_ref`、`method`。候选行字段**恰为**
`candidate_id / x / formula`——混入 measured / value / label 即拒：「候选池由
约束库在 T0 重建，不从结果反推」（架构 §17.2 陷阱三）在写入端机械生效。
真 DDL 的 `params_json` 已足够承载上述字段，本轮**不新增 migration**。

## 运行

```bash
# 单元测试（零依赖，假连接，不需要 psycopg）
python -m unittest discover -s datahub -q

# 起服务（需要 psycopg 与已执行 001/002/003 的库）
python -m datahub.service --dsn "$DATABASE_URL" --tenant T-0001 --port 8080

curl -s localhost:8080/healthz -H 'X-Tenant-Id: T-0001'
curl -s -X POST localhost:8080/formulas/import \
  -H 'X-Tenant-Id: T-0001' -H 'Idempotency-Key: imp-20261207-0001' \
  -H 'Content-Type: application/json' \
  -d '{"source_ref":"./rows.json"}'
```

## 替身清单（一期不做，接口不变）

- `source_ref` 读取走本地文件/目录，MinIO 对象存储待接
- 契约要求 202 + 任务视图，本切片同步执行后返回 `status=succeeded`；真实实现应入 `batch` 队列
- 幂等键表是进程内内存，真实实现应落库并跨实例共享
- `formula_component.material_id` 按 `material_code` 解析主数据，主数据缺失即报错（不静默跳过）
- 血缘去重是「先查后插」应用层幂等（001 无唯一约束）；单语句 `INSERT … WHERE NOT EXISTS`
  原子化与 DB 级唯一索引列入后续硬化项
- 事件消费在本服务进程内就地完成（import/freeze 发出即消费）；跨服务事件
  （`ModelTrained` / `ExperimentCompleted` / `RecommendationIssued`）的消费入口是
  `LineageWriter.consume(envelope)`，真实部署应由事件订阅方回放 `domain_event` 后调用
