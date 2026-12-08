# 数据库迁移

## 约定

1. **命名**：`NNN_<名称>.sql` + 同名 `.down.sql` 回滚脚本，编号递增、不可复用。
2. **风格**：扩展-收缩（架构 §18.4）——迁移只做扩展（加表/加列/加默认值）；破坏性变更（删列/改类型）拆两步，先扩展双写、数据回填后再收缩，每步各有回滚。
3. **事务**：每个迁移单事务执行，失败整体回滚；PostgreSQL DDL 可事务化。
4. **RLS**：所有业务表带 `tenant_id` 并启用 `FORCE ROW LEVEL SECURITY`；策略由会话变量 `app.tenant_id` 驱动。连接池借出必须 `SET LOCAL app.tenant_id = ...`，归还时 RESET（架构 §18.3）。
5. **离线链路红线**：训练任务使用 `adhe_ml_training` 低权限角色（只读 + RLS），禁止高权限直读全库（§18.3）。
6. **审计**：`audit_event` 只追加、按月分区；运维需提前建下月分区，`audit_event_default` 兜底。
7. **数据红线**：迁移文件与 seed 数据不得包含真实配方、实测数据、密钥。

## 验证（DoD：可无错执行并回滚）

**状态（2026-12-07）**：**执行验证已通过**——`up → 断言 → down → up → 断言` 全链路绿灯，
PostgreSQL 16.14（`pgvector/pgvector:pg16`）；断言组 A–O 共 77 条（001/002 的 29 条 +
003 的 21 条 + 004 的 14 条 + 005 的 13 条，含 RLS 与角色权限），× 2 轮 + down 干净检查。
复现命令：

```bash
# 推荐：一条命令跑完 up / 断言 / down / up / 断言（Docker 一次性容器）
bash db/migrations/verify/run_verify.sh

# 指定镜像（本机 Docker Desktop 无 HTTPS 代理时用本地已有镜像）
PG_IMAGE=pgvector/pgvector:pg16 bash db/migrations/verify/run_verify.sh

# 已有 PG 实例
DATABASE_URL=postgres://... bash db/migrations/verify/run_verify.sh
```

断言清单见 [`verify/`](verify/)：A 结构口径（表数 / 枚举 / RLS 覆盖 / 触发器 / 角色 / 分区）、
B 状态机与追加写（九态白名单、T0 起步、追加写、分区路由）、C RLS 隔离、D 角色权限。
CI 中由 `.github/workflows/ci.yml` 的 `migrations` job 以 `postgres:16-alpine` 持续守护。

**执行验证发现并修复的两处真实缺陷**（静态机械校验未能覆盖）：

1. **`calib_stat.window` 列名撞 PostgreSQL 保留字** —— `window` 是窗口函数关键字，
   未加引号时 `CREATE TABLE` 直接语法报错，**001 此前根本无法在真实库执行**。
   已改名 `window_label`（001 从未在真实库落地，无兼容负担；加引号会让后续每个查询
   都必须写 `"window"`，属长期口径陷阱，故选择改名）。同步更新 `F01-F02-DETAIL-DESIGN.md`。
2. **`001_init_schema.down.sql` 回滚顺序缺陷** —— `REVOKE ALL ON SCHEMA app, ...`
   排在 `DROP SCHEMA app CASCADE` 之后，必然报 `schema "app" does not exist`，
   回滚脚本整体失败。已把权限撤销前移到 DROP SCHEMA 之前。

> 历史记录：2026-11-24 曾通过静态机械校验（事务平衡、创建顺序拓扑检查、RLS 全覆盖、
> 枚举口径比对）。本次执行验证证明**静态校验不足以替代实机执行**——上述两处缺陷
> 均只在真实 PG 上暴露。

**002（2026-11-25）**：`model_registry` 迁移白名单触发器（B09 §2.3，与 `experiment_transition_guard` 同构）。白名单与 `lifecycle/store.py ALLOWED_TRANSITIONS` 由 `lifecycle/test_lifecycle.py` 镜像断言机械绑定（DoD 2）；INSERT 必须从 `registered` 起步（门禁失败=不入册）；回滚=路由回切非状态迁移，白名单不含任何回退迁移；双 production 并行数守卫在服务层（行级触发器不约束跨行数量）。

## 表清单（001）

核心：`tenant` `project` `material` `material_batch` `formula` `formula_version`(append-only) `formula_component` `process_condition` `metric_definition` `doe_design` `experiment`(状态机触发器) `test_result` `quality_rule` `prediction_log` `feature_set` `dataset_snapshot` `model_registry` `recommendation` `calib_stat`(F1 物化) `lineage_edge` `audit_event`(分区 append-only)。

枚举口径与架构对齐：`experiment_state`（§6.1 九态）、`fidelity_level`（experiment/simulation/literature，§3.2/§3.4）、`ood_tier`（none/advisory/severe，评审定版）、`interval_level` 仅 0.50/0.70/0.90（§5.2 三档）。

## 003_datahub_event_store.sql（R3.3）

`data-hub-svc` 可运行化所需的存储补齐。接真库时暴露的三处存储缺口：

1. **`domain_event` + `domain_event_chain_head`** —— §16.4 事件信封（10 字段）+ 审计哈希链
   在库里无处可放。001 的 `audit_event` 是 §8.3 的 actor/action/object_ref 审计，与事件信封
   **零字段交集**；骨架把两者混成一张表，正是口径错位的根因。003 拆开：信封与哈希链归
   `domain_event`，`audit_event` 语义不变。哈希链用 `pg_advisory_xact_lock` 按租户串行化。
2. **`quality_rule` 补 `expression` / `scope_json`，`code`/`description` 更名
   `rule_id`/`message`** —— §7.1 明确规则按 `rule_id, level, expression, scope, message`
   存储。没有 `expression` 谓词名存不下、规则无法执行；没有 `scope` 项目/材料体系过滤失效。
3. **`qc_reject`（追加写）+ `qc_review_queue`** —— B05 的两处内存替身表。失败样本库按
   「负结果一等数据」立场追加写：修正后重导入以新批次追加，原始阻断行不删改。

四张新表均纳入与 001 同构的 RLS（`app.tenant_id` + FORCE）与三角色最小权限授权。

**约束陷阱**（本轮实测）：`reason_codes` 的非空约束必须用 `cardinality()`，不能用
`array_length(arr, 1) >= 1` —— 后者对空数组返回 NULL，`NULL >= 1` 判为通过，空数组可写入。
`scope_json` 的 2 元组约束用 `CASE` 求值，避免 `AND` 短路顺序不保证导致错误类型漂移
（非数组会落成运行期错误而非 `check_violation`）。

## 004_experiment_state_log.sql（R3.4）

`experiment-svc` 可运行化所需的存储补齐。对契约与接真库暴露的三处缺口：

1. **`experiment_state_log` 新增（append-only）** —— B04 契约 `ExperimentView`
   要求 `state_log`（追加写状态日志，可审计反查），001 只有 `experiment` 表。
   状态日志是审计数据，不删不改；白名单合法性由 `experiment_transition_guard`
   与应用服务 `experiment/machine.py` 双侧强制（镜像断言机械绑定）。
2. **`experiment` 补 `priority` 列** —— B04 契约 `createExperiment.priority`
   枚举（normal/high）在 001 无处可放；同类缺口的第三次出现（事件信封 /
   quality_rule 的 expression / state_log）。附 CHECK 约束。
3. **列名 `logged_at` 而非契约字段名 `at`** —— `AT` 是 PostgreSQL 保留字
   （同 003 修掉 `window` 的教训），JSON 视图层映射回 `at`。

**授权教训**（执行验证 L3 揪出）：001 的 `ALTER DEFAULT PRIVILEGES` 会给新表
自动带上 SELECT/INSERT/UPDATE/DELETE，显式 `GRANT SELECT, INSERT` 压不掉默认
授权——追加写表最小授权必须显式 `REVOKE UPDATE, DELETE FROM adhe_app_rw`。
权限缺失报 `insufficient_privilege`，比触发器异常更早暴露误用。

## 005_model_artifact.sql（R3.10）

**目的**：active-learning surrogate 接真——`model_registry.artifact_ref` 的
MinIO 引用在一期无法解析（对象存储未接），模型工件在库里无处可放，
`RegistrySurrogate` 无法从注册表加载模型。补一块**数据库内工件存储**：
`model_artifact`（payload = 可反序列化的树集成 JSON，checksum = 规范化
JSON 的 sha256），`artifact_ref` 以 `db://model_artifact/<model_version>`
指向本表；MinIO 接通后工件外移，本表整体下线走 down 迁移。

**设计要点**：
1. **append-only**（`reject_mutation` 触发器）：模型工件版本不可变——重训
   产生新 model_version，同版本重发即拒绝（应用层 `save_artifact` 先查后插 +
   DDL `(tenant_id, model_version)` UNIQUE 双保险）。
2. **checksum 必须复算**：加载侧（`load_artifact`）对 payload 重算规范化
   sha256 与库内比对，不匹配即拒载——防静默损坏。
3. **授权沿 004 教训**：显式 `REVOKE UPDATE, DELETE FROM adhe_app_rw`（001 的
   `ALTER DEFAULT PRIVILEGES` 会给新表自动带上全量权限）。
4. **验证断言的教训**：append-only 表**没有清理段**——superuser 也被
   `reject_mutation` 拦截，DELETE 夹具行会直接报错；跨轮由 down 005 整表
   重建保证无残留（断言组 M/N/O 共 13 条 × 2 轮全绿）。

## 006_recommendation_batch_code.sql（R3.13）

**背景**：active-learning-svc 推荐批次的契约标识 `recommendation_batch_id`
（RB-YYYYMMDD-xxxxxxxx）在 001 的 recommendation 表无处可放——契约字段缺列的
第四次出现（事件信封 / quality_rule.expression 003、experiment.priority 004、
本列 006）。

**设计要点**：
1. **batch_code 补列 + UNIQUE (tenant_id, batch_code)**：批次可反查，
   experiment-svc 采纳时按 code 解析 recommendation uuid 落
   `experiment.recommendation_id`（uuid FK），批次语义就此对齐；
2. **采纳回写归 experiment-svc**：state → accepted + decided_by/decided_at
   在消费推荐时执行（recommendation 非 append-only，state 枚举沿 001）；
3. **权限零变更**：列继承表既有授权——`ALTER DEFAULT PRIVILEGES` 只影响新表
   （005 教训），补列无需额外 REVOKE/GRANT；P8 断言补列后 FORCE RLS 保持；
4. **断言组 P（7 条 × 2 轮）**：列存在且 NOT NULL、唯一索引在位、契约批次
   标识可落库且 state 默认 proposed、同租户重发被拒、跨租户同 code 合法
   （per-tenant 唯一语义）、采纳回写、RLS 不弱化。dataset_snapshot 为
   append-only——夹具用 `ON CONFLICT DO NOTHING`（DO UPDATE 会被
   reject_mutation 拦，005 教训），recommendation/doe_design 测试行按前缀清理。
