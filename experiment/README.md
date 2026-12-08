# experiment-svc 可运行实现（R3.4）

R3.3 用 `datahub/` 验证了「契约 → 可运行」的切片路径（并暴露五类只有接真库
才看得见的问题），R3.4 沿同一路径落地第二个服务：**实验状态机 + 结果回写**
（§4.1 / §6.1）。

## 范围与边界

对齐 `packages/contracts/openapi/experiment-svc.json` 的三个操作：

| 操作 | 路径 | 语义 |
|---|---|---|
| `createExperiment` | `POST /experiments` | 创建实验，初始态 RECOMMENDED，写创建状态日志 |
| `transitionExperiment` | `POST /experiments/{id}/transitions` | 九态白名单迁移；非法迁移 409 `/errors/invalid-transition`；每次迁移写 `experiment_state_log` |
| `getExperiment` | `GET /experiments/{id}` | 实验视图 + 状态日志时间线（可审计反查） |

**边界**（§4.1）：experiment-svc 只负责状态迁移与结果回写，**不做质量判定**
——QC_PENDING 之后的 ACCEPTED/REJECTED 由质量判定方（data-hub-svc 规则引擎，
§7.1）驱动，本服务只校验迁移合法性并落日志。事件只发 `ExperimentCompleted`
（目录注册 publisher == experiment-svc）；`DataAccepted`/`DataRejected` 的
publisher 是 data-hub-svc，归 QC 侧，本服务不越界发出。

## 模块结构

| 文件 | 职责 |
|---|---|
| `machine.py` | 九态迁移白名单 `EXPERIMENT_TRANSITIONS`（单一来源）；`check_transition` 非法即抛；`REASON_REQUIRED`（REJECTED/CANCELLED 必填原因，负结果一等数据） |
| `service.py` | 三操作实现 + 标准库 HTTP 层（`X-Tenant-Id` / `Idempotency-Key` 强制、幂等重放/冲突、RFC 9457） |
| `test_experiment.py` | 41 项测试：白名单镜像、服务逻辑、契约守护、HTTP 层 |

**机械绑定**：`EXPERIMENT_TRANSITIONS` 必须逐字镜像 `001_init_schema.sql` 的
`experiment_transition_guard` 白名单——`test_experiment.py` 用正则从 SQL 反解
做相等断言（与 `lifecycle/test_lifecycle.py` 对 002 的镜像断言同构）。

## 共享存储适配层

与 data-hub 共享主数据与事件流（§4.1），复用 `datahub.pg_store.PostgresStore`
与 `datahub.mapping` 的统一表注册表（本切片新登记 `experiment` / `test_result` /
`metric_definition` / `experiment_state_log` 四张表）。RLS 立场不变：租户隔离
由 `app.tenant_id` + FORCE ROW LEVEL SECURITY 在库侧强制，应用层不重复过滤。

## 接真库 / 对契约暴露的真实缺口（004 迁移）

1. **`experiment_state_log` 在 001 中不存在** —— B04 契约 `ExperimentView`
   明确要求 `state_log`（追加写的状态日志），001 只有 `experiment` 表本身。
   004 新增该表：append-only（`reject_mutation` 触发器）+ RLS + **最小授权**
   （`adhe_app_rw` 仅 SELECT+INSERT；`ALTER DEFAULT PRIVILEGES` 会给新表自动
   带 UPDATE/DELETE，须显式 REVOKE——执行验证 L3 断言揪出的真实缺陷）。
2. **契约 `priority` 字段在 001 中无处可放** —— `createExperiment` 有
   `priority` 枚举（normal/high），`experiment` 表没有对应列。004 补列 + CHECK。
   这是同类缺口的第三次出现：state_log（004）、quality_rule 的
   expression/scope（003）、事件信封（003）。
3. **契约字段名 `at` 是 PostgreSQL 保留字**（同 003 修掉的 `window` 教训）——
   库列名用 `logged_at`，JSON 视图层映射回 `at`。

## COMPLETED 的结果回写约定

契约只约束「COMPLETED 时必带测试结果集」，行结构按 DDL `test_result` 列承载：

```json
{"results": {"items": [
  {"metric": "tg_like", "value": 152.3, "unit": "°C",
   "measured_at": "2026-12-07T09:00:00+00:00"},
  {"metric": "lap_shear_like", "value": 18.6, "unit": "MPa",
   "test_standard": "GB/T 7124"}
]}}
```

* `metric` 按 code 解析 `metric_definition`，不存在即 400（不静默跳过）；
* `measured_at` 落 `test_condition_json.measured_at`（DDL 无独立列，不丢弃）；
* 非基准单位：`raw_value`/`raw_unit` 审计保留（§3.3 口径）；
* `results.items` 为空 → `ExperimentCompleted.has_results=false`
  （空转/失败完成，负结果留档）。

## 替身清单（一期不做，接口不变）

* 质量判定：QC_PENDING → ACCEPTED/REJECTED 的判定引擎接入待 data-hub QC
  链路补齐（本切片状态机与日志已就位）；
* 幂等键表：进程内内存（同 data-hub-svc 替身），真实实现落库跨实例共享；
* `recommendation_batch_id` 双口径（R3.13 批次语义对齐）：契约批次标识
  （RB-YYYYMMDD-xxxxxxxx，006 `recommendation.batch_code`）按 code 解析
  recommendation uuid 落 `experiment.recommendation_id`（uuid FK），采纳即
  回写批次 accepted/decided_by/decided_at；uuid 直存仍兼容（一期过渡）；
* 异步/事件外发：`domain_event` 落表即事件流，无独立消息总线。

## 验收

* 41 项测试全过（九套件 251 项回归不退化）；
* 迁移实机执行验证：004 纳入 `db/migrations/verify/run_verify.sh`
  （新增 I/J 结构与约束 + K/L RLS 与角色共 14 条断言 × 2 轮全绿）；
* HTTP 层与 data-hub 同口径：缺租户头/幂等键 400、非法迁移 409
  invalid-transition、错误一律 RFC 9457 Problem Details。

启动：`python -m experiment.service --dsn postgresql://... --tenant T-0001`（端口 8081）。
