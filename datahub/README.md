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
| `service.py` | 标准库 `http.server` 的三个操作，对齐 `openapi/data-hub-svc.json` |
| `test_datahub.py` | 57 项：映射 / 信封 / 落表 / 假连接驱动的 pg_store / HTTP 契约层 / **骨架事件契约守护** |

## 依赖方向

```
datahub ──→ ingest（规则与 QC 单一来源）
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
