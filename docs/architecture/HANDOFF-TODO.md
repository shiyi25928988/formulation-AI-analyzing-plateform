# 交接 TODO（2026-11-25 · 切换工作电脑）

> 本文件为跨机器交接快照。新环境 clone 本仓库后，以本文档 + `ITERATION_BACKLOG.md` §5（迭代记录）+ `R2-ACCEPTANCE-SUMMARY.md` §6（保留项）为权威进度源，无需其他会话上下文。
> **当前 HEAD**：R3.14 交付（`c5ef73a` 代码 / `b2bdcda` 文档；见 git log / ITERATION_BACKLOG §5 R3.14 行）。每完成一项，请更新本文档勾选状态并按惯例提交。

## 环境基线（新电脑需重建）

- Python ≥ 3.13，**测试零第三方依赖**（全部测试只用标准库 `unittest`）
- `datahub/` 起真实服务需要 `psycopg`（`pip install psycopg`）；单元测试用假连接，**不需要**该依赖
- Git（`.gitattributes` 已统一 LF，Windows 下无需额外配置）
- 可选：Docker（跑 `db/migrations/verify/run_verify.sh` 用；CI 已内嵌 PG 16）

## 测试基线（2026-12-08 复跑十三套件 471 项全过）

| 套件 | 数量 | 运行方式（注意目录差异） |
|---|---|---|
| lifecycle | 45 | 仓库根：`python -m unittest discover -s lifecycle -q` |
| skeleton | 27 | 仓库根：`python -m unittest discover -s skeleton -q` |
| canary | 16 | **必须在 `canary/` 目录内**：`python -m unittest test_canary -q` |
| features | 13 | 仓库根：`python -m unittest discover -s features -q` |
| replay | 10 | 仓库根：`python -m unittest discover -s tests/replay -q`（若 discover 失败则进目录直跑 `test_replay`） |
| contracts | 18 | **必须在 `packages/contracts/tools/` 目录内**：`python -m unittest test_contracts -q`；校验器：`python tools/validate.py`（同目录） |
| ingest | 29 | 仓库根：`python -m unittest discover -s ingest -q` |
| datahub | 114 | 仓库根：`python -m unittest discover -s datahub -q`（57 基础 + 40 血缘 + 17 约束池写入端） |
| experiment | 44 | 仓库根：`python -m unittest discover -s experiment -q` |
| prediction | 44 | 仓库根：`python -m unittest discover -s prediction -q` |
| optimization | 36 | 仓库根：`python -m unittest discover -s optimization -q` |
| active_learning | 57 | 仓库根：`python -m unittest discover -s active_learning -q`（27 服务层 + 10 HTTP/事件总线 + 16 surrogate/pool 接真 + 4 批次落表） |
| web | 18 | 仓库根：`python -m unittest discover -s web -q`（demo 装配 + 反代契约 + 降级语义 + 候选池落表） |

**一键复跑全部**：`python .github/scripts/run_suites.py --expect 471`
（目录差异已固化在脚本里，不必再手工切目录）
**迁移执行验证**：`bash db/migrations/verify/run_verify.sh`（需 Docker 或 `DATABASE_URL`；001–006 断言组 A–P 共 84 条 × 2 轮）
**前端演示**：`python web/serve.py`（默认 9090，五服务进程内拉起；端口被系统保留时逐个 `--experiment-port 18081` 等覆盖）

## TODO

### 1. [x] 保留项 2：Docker 执行验证 001/002 迁移（已交付，2026-12-07）

**结果**：`up → 断言 → down → up → 断言` 全链路绿灯（PostgreSQL 16.14，22 项行为断言 × 2 轮
+ down 干净检查，退出码 0）。复现：`bash db/migrations/verify/run_verify.sh`。

**执行验证揪出两处静态校验漏掉的真实缺陷**（均已修）：

1. `calib_stat.window` 撞 PostgreSQL 保留字 —— `CREATE TABLE` 直接语法报错，
   **001 此前根本无法在真实库执行**；改名 `window_label`（无兼容负担，见 DDL 注释）
2. `001_init_schema.down.sql` 中 `REVOKE ON SCHEMA app` 排在 `DROP SCHEMA app` 之后 ——
   回滚必然报 `schema "app" does not exist`；权限撤销已前移

**产出**：`db/migrations/verify/`（`run_verify.sh` + A/B 与 C/D 两份断言 SQL + README），
CI `migrations` job 持续守护。断言覆盖：24 表 / 10 枚举 / 20 表 FORCE RLS / 4 触发器 /
九态与 T1–T5 白名单 / 追加写 / 分区路由 / 三组角色权限 / 跨租户隔离。

### 2. [x] 保留项 3：CI 接入（已交付，2026-12-07）

- `.github/workflows/ci.yml` 三 job：`suites`（七套件 + 契约校验器）、`migrations`（PG 16 执行验证）、
  `redline`（数据红线扫描）
- **目录差异已固化进脚本**：`.github/scripts/run_suites.py` 统一处理 canary / contracts
  必须在自己目录内跑的问题，并带 `--expect 210` 防止测试被静默删减
- `.github/scripts/check_redline.py`：受控文件扫描数据 / 权重 / 密钥扩展名 + 迁移脚本凭据字面量
- 零依赖：Python 3.13 + 标准库，无 pip 安装步骤

### 3. [x] 保留项 4：骨架 step8 改造，接入 lifecycle 正式门禁（已交付，2026-12-07）

- step4/step8 统一走 `lifecycle.gates.run_register_gate`（G0–G5，口径 production-rel）+ `ModelLifecycleStore.register`；骨架自带简化门禁已删除
- `exclude_from_train` 跨代逻辑保持；G1 按本次实际训练行复现（`train_rows` 参数，修复增量重训假失败）
- 回归 153 项全过（skeleton 25）；R3.3 起 ID 口径改契约 pattern

### 4. [x] 保留项 6：model_registry 双 schema 暂存合并（已交付，2026-12-07）

- 骨架行统一由 `ModelLifecycleStore.register` 建立，字段与生命周期行一致（`model_version / model_stage / gate_report / metrics_json` 等）
- 骨架版本号空间 `SK-xxx`，与生命周期编排 `MV-xxx` 不冲突；`TestRegistrySingleSchema` 断言无 legacy 字段
- **R3.3 修正**：契约 `ModelVersion` pattern 只接受 `M-v<major>.<minor>.<patch>`，`SK-xxx`/`MV-xxx` 均违约；
  已统一为 semver，骨架与生命周期共用同一版本号空间（都数 `model_registry` 行数取下一个 major）

### 5. [ ] 保留项 5：替身口径清单替换为生产实现（长期项，一期不实现）

五项替身的生产替换路径（仅在验收汇总 §6 维护清单）：①~~artifact 校验和~~ **R3.11 已接真**（`save_artifact` 规范化 JSON sha256 + T1 `load_artifact` 复算；MinIO 字节流哈希待对象存储接入）；②影子观察量（重复探测计 prediction_log → 真实请求节拍）；③灰度分流（阶梯替身 → 真实流量分片）；④C2/T2 中位偏差（合成对拍 → 真实双版本在线对拍）；⑤OOD 两级 severe 拒答替身。model_registry / feature_set 替身**列口径**已对齐真 DDL（R3.11，列名 ⊆ mapping 规格断言钉住）。

### 6. [x] R3 首轮：B05 数据导入 + QC 阻断级规则引擎（已交付，2026-12-07）

- 产出 `ingest/`：声明式规则集 + 三路处置 + `qc_reject` 失败样本库 + QC 报告；规则版本随快照冻结；骨架步骤 1 已接正式引擎（替身收口）
- 29 项验收测试全过；七套件合计 149 项全过；见 `ingest/README.md` 与 `CHANGELOG.md` R3 条目
- 迭代规则：立场稳定（§1 排序 / ADR-01/02/03/12 变更需评审）、先证据后实现、文档与代码同批提交、每轮只解一个主矛盾、数据红线不可协商
- **R3 全程不做**：真实数据接入、多租户 UI、LIMS 对接、知识图谱、生成模型、GNN、私有 LLM

### 7. [x] R3.3：data-hub-svc 可运行化（已交付，2026-12-07）

**主矛盾**：9 个服务此前只有纸面契约，零实现——无 HTTP 层、无数据库驱动。

**产出**：

- `db/migrations/003_datahub_event_store.sql` + `.down.sql`：`domain_event`（§16.4 信封 10 字段 +
  审计哈希链 + 幂等键）、`domain_event_chain_head`（`pg_advisory_xact_lock` 串行化）、
  `quality_rule` 补 `expression`/`scope_json` 并更名 `rule_id`/`message`、
  `qc_reject`（追加写）、`qc_review_queue`；四表纳入 RLS 与三角色授权
- `db/migrations/verify/003_assertions.sql` + `003_rls_assertions.sql`（E/F/G/H 组）
- `datahub/`：`mapping` / `events` / `pg_store` / `rule_repo` / `service` + 57 项测试
- 契约补录 `ImportRowRejected`（导入行维度阻断明细）

**接真库才暴露的五类问题**（静态校验与内存替身均无感）：

1. §16.4 事件信封 + 哈希链在库里无处可放（001 的 `audit_event` 是 §8.3 的 actor/action 审计，
   与信封零字段交集——骨架把两者混成一张表，正是口径错位的根因）
2. `quality_rule` 缺 `expression` 与 `scope` 两列（§7.1 明确按 `rule_id, level, expression,
   scope, message` 存储），规则无法执行、无法按项目/材料体系过滤
3. `qc_reject` / `qc_review_queue` 在 001 中不存在
4. **8 处运行时契约违规**——契约校验器只校验契约文件，不校验代码发出的 payload
5. 规则集指纹依赖元组顺序，落表后行序不保证 →「规则版本随快照冻结」失效

**验证**：八套件 **210 项全过**；迁移执行验证 **97 项断言**（原 55），rc=0；契约校验器五类 PASS；
数据红线零违例（103 个受控文件）。

**遗留替身**：`source_ref` 走本地文件读取（MinIO 待接）；202 任务视图同步执行（应入 `batch` 队列）；
幂等键表进程内内存（应落库跨实例共享）。

### 8. [x] R3.4：experiment-svc 可运行化（已交付，2026-12-07）

**产出**：

- `db/migrations/004_experiment_state_log.sql` + `.down.sql`：`experiment_state_log`
  （append-only 状态日志，`reject_mutation` 触发器 + RLS + **最小授权**）、
  `experiment` 补 `priority` 列（契约字段无处可放，同类缺口第三次出现）
- `db/migrations/verify/004_assertions.sql` + `004_rls_assertions.sql`（I/J/K/L 组，
  新增 14 条断言；两轮执行验证全绿）
- `experiment/`：`machine`（白名单镜像 001 DDL，机械绑定断言）/ `service`
  （三操作 + HTTP）/ 41 项测试；与 `datahub` 共享 `pg_store` 与表注册表
  （新登记 `experiment` / `test_result` / `metric_definition` / `experiment_state_log`）

**接契约/真库才暴露的三处缺口**：

1. `experiment_state_log` 在 001 中不存在——B04 契约 `ExperimentView` 明确要求
   `state_log`，001 只有 `experiment` 表本身
2. 契约 `priority` 字段在 001 无处可放（同 quality_rule 的 expression、事件信封）
3. **001 的 `ALTER DEFAULT PRIVILEGES` 会给新表自动带上 UPDATE/DELETE**——
   显式 `GRANT SELECT, INSERT` 压不掉默认授权，追加写最小授权必须显式
   `REVOKE`；执行验证 L3 断言揪出，权限缺失报 `insufficient_privilege`
   比触发器异常更早暴露误用
4. 契约字段名 `at` 是 PG 保留字（同 `window` 教训）→ 库列名 `logged_at`，
   视图层映射

**边界**：只发 `ExperimentCompleted`（目录 publisher == experiment-svc）；
`DataAccepted`/`DataRejected` 归 data-hub-svc QC 侧，不越界。

**验证**：九套件 **251 项全过**（experiment 41）；迁移执行验证 A–L 64 条 × 2 轮全绿。

**遗留替身**：质量判定引擎接入待 data-hub QC 链路补齐；幂等键表进程内内存；
`recommendation_batch_id` 按 uuid 直存（批次 code 解析待补）。

### 9. [x] R3.5：prediction-svc 可运行化（已交付，2026-12-07）

**主矛盾**：验证无状态推理服务的契约形态——无迁移、无事件、无 RLS，红线全压在响应结构上。

**产出**：

- `prediction/` 四文件：`featurize`（FormulaSpec → FS-v1.0 八维，role 铺开 +
  工艺换算，与 data-hub 导入侧共享口径）/ `ood`（包络两级处置，未装配一律 severe）/
  `service`（ModelBundle 注入 + 三操作 + HTTP）/ 44 项测试
- CI：十套件 295 项（--expect 同步 251 → 295）

**契约红线机械化落实**（每条都有测试钉住）：

1. provenance 三元组必返 + pattern 正则断言
2. 三档区间必返，未校准档 `calibrated=false` 显式标记（关校准只改标记不省略结构）
3. severe OOD 拒答：value/intervals/explanation 整体缺省；advisory 强制 `advisory_only`
4. OOD 不可关闭；explain 可降级 deferred；错误响应不携带任何预测结果
5. training-serving skew：特征集版本不一致装配即拒（ADR-04）
6. 幂等重放标记走响应头 `Idempotency-Replay`（PredictResponse additionalProperties=false）

**遗留替身**：模型工件从 model_registry + MinIO 加载（现构造注入）；OOD 生产检测器
（§5.3）；解释器 shap-group；candidate_set_ref 走本地文件（MinIO 待接）；
批量任务同步执行（应入 batch 队列）。

### 10. [x] R3.6：lineage_edge 血缘写入（已交付，2026-12-07）

**主矛盾**：§7.3 血缘零代码，而验收硬指标「溯源完整率 100%」依赖它。纯代码切片——
001 已有 `lineage_edge` 表 + 双向索引 + RLS 组，无需新迁移。

**产出**：

- `datahub/lineage.py`：`DERIVATIONS` 推导规则表（5 类事件 → 边，只消费契约
  payload 真实存在的字段）；`consume(envelope)` 事件消费式写边（先查后插幂等）；
  `record_snapshot_sources()` 冻结补录 `snapshot →derived_from→ formula_version`
  （payload 不带来源行清单，只有冻结现场知道——事件推导 + 写服务补录的混合路径）；
  `trace()` 双向 BFS（正向溯源 src→dst / 反向影响面 dst→src，环安全 + depth 截断）；
  `audit()` 溯源完整率（三段必需边 featurized_by / trained_on / derived_from）
- **边方向约定**：边 = 下游消费者 → 上游来源，正向/反向语义由此单一约定导出
- `datahub/service.py`：import/freeze 就地消费血缘；HTTP 增 `GET
  /lineage/{type}/{id}/trace` 与 `GET /lineage/audit/{model_version}`（契约外扩展，
  /healthz 同级）
- CI：十套件 335 项（--expect 同步 295 → 335；datahub 套件 57 → 97）

**验证**：十套件 335 项全过；无新迁移（verify A–L 断言不变）。

**遗留替身**：血缘去重是应用层「先查后插」（001 无唯一约束；单语句原子化与 DB 级
唯一索引列入硬化项）；跨服务事件消费入口是 `LineageWriter.consume()`，真实部署应由
事件订阅方回放 `domain_event` 后调用；`predicted_by`（预测→模型）边待 prediction_log
落库后补推导规则。

### 11. [x] R3.7：optimization-svc 可运行化（已交付，2026-12-07）

**主矛盾**：推荐闭环第一环。无迁移、无事件、无 RLS 写入；契约 `x-service-boundary`
「不直接调模型，推理一律经 prediction-svc」机械化落实。

**产出**：

- `optimization/pareto.py`：纯函数核心（dominates / nondominated_sort /
  rank_front / evaluate_budget_cap）；一期 O(n²) 第一层前沿，不引入 NSGA-II
- `optimization/service.py`：`ConstraintChecker`（复用 ingest QC 引擎，
  FormulaSpec → FS-v1.0 行向量再判定；hint 不进响应——契约 severity 枚举
  仅两档）+ `ParetoService`（三操作 + 任务态 + 幂等）+ HTTP
- **predictor 注入端口**：签名对齐 prediction-svc /predict 响应；缺失即拒绝
  构造。`main()` 内置 prediction-svc HTTP 客户端默认装配
- 三类整点剔除（各计数）：blocking 约束违规（不占推理预算）/ severe OOD /
  provenance 混版本与 skew（feature_set_version 与请求不符，ADR-04）；
  全点剔除 → 任务 failed（failure.reason + retryable）
- `max_evaluations` 严格计数（§5.3 防高维退化）；预算非法 400
- 36 项测试；CI 十一套件 371 项（--expect 335 → 371）

**实测口径**：DEFAULT_RULE_SET 对合法配方判 hint 级无 blocking；工艺温度
规则 R-05 只有下限——「工艺边界」完整化属规则库扩展，不在本切片。

**遗留替身**：任务态/前沿进程内 dict（应入 batch 队列表）；同步执行（契约
语义为分钟级异步搜索）；`max_runtime_s` 暂不强制；proposer 候选池待接
data-hub 历史配方版本 + MinIO；predictor HTTP 客户端无重试/熔断。

### 12. [x] R3.8：active-learning-svc 服务层（已交付，2026-12-07）

**交付**：`active_learning/` 三文件（acquisition 四策略 + service 两操作 + 27 项测试）。
**红线**：severe OOD 披露而非剔除（与 prediction/optimization 语义相反，契约明文）；未校准不返 intervals（interval schema 红线「宁缺毋假」）；`RecommendationIssued` 过运行时契约门禁 + publisher 交叉检查；候选池纪律（§17.2 陷阱三，pool_reader 注入）；ADR-04 skew 即拒。
**采集函数**：active_ucb（§17.2 口径自回放移植，β=0.8）/ active_ei（target_min EI）/ doe_latin（分层贪心 + 占用平局裁决）/ doe_full_fractional（maximin）+ `select_diverse` 去冗余。
**替身**：emit 事件汇（R3.9 已接）/ pool_reader / 幂等跨实例 / 批次落表（001 无表）——见 `active_learning/README.md`。

### 13. [x] R3.9：active-learning-svc HTTP 层 + 事件总线（已交付，2026-12-07）

**交付**：HTTP 层（两操作 + healthz，RFC 9457，`Idempotency-Replay` 响应头，端口 8082）+ `pg_event_sink` 事件总线适配（`domain_event` §16.4 信封 + 哈希链；双门禁换通道不弱化）+ `main()` 接线 `LineageWriter.consume`——推荐批次自动成 `recommended_by` 血缘边。37 项测试（+10）。
**立场**：门禁先于落库（越界 publisher 不产生半写）；`main()` 不装 surrogate/pool_reader 替身（诚实失败）；事件投递沿 experiment 同步消费惯例，outbox 待接。

### 14. [x] R3.10：active-learning 接真（已交付，2026-12-07）

**交付**：migration 005 `model_artifact`（append-only 工件存储 + checksum 复算）+
`active_learning/surrogate.py`（`TreeEnsemble` 与回放逐位等价、`save_artifact`/
`load_artifact`、`RegistrySurrogate` 真DDL口径 + stage/ref/指标三重守卫、
`DbPoolReader` `doe:` 候选池）+ `assemble_service` 真库装配（bundle 从
registry 行构造，provenance 不容猜测）+ `metrics_allowed` 装配指标绑定。
53 项测试（+16）；迁移断言 A–O 77 条 × 2 轮全绿。
**立场**：stage/ref/checksum 三重门禁，任一不过拒载；训练侧落 `save_artifact`
未接（lifecycle 注册仍内存替身列口径，保留项 5）；append-only 表无清理段
（superuser 也被拦，跨轮靠 down 重建）。

### 15. [x] R3.11：训练侧落工件 + 替身列口径对齐真 DDL（已交付，2026-12-07）

**交付**：T0 注册即落工件——门禁全过先 `save_artifact`（append-only
model_artifact）再入册，失败候选不落工件（append-only 无孤儿）；注册行
真 DDL 列口径（version/stage/artifact_ref/feature_set_id/dataset_snapshot_id/
metrics_json，门禁报告移入 `metrics_json.gate_report`），「列名 ⊆ mapping
规格」断言机械钉住（**保留项 5 的 model_registry 部分收口**）；T1 守卫①
升级为 `load_artifact` checksum 复算（真校验）、守卫②走 feature_set.
`definition_hash`；训练实现 BaggedEnsemble → TreeEnsemble（逐位等价已钉住，
训练产物即可序列化；G1 复现不再借回放替身）；feature_set 行真 DDL 口径
（definition_hash/generator_version）；内存镜像 APPEND_ONLY 补 model_artifact；
闭环测试钉住「训练落工件 → RegistrySurrogate 加载 → 逐位复现预测」。
测试 424 → 426 项（CI `--expect` 同步）。
**立场**：工件落表以门禁通过为前提（先落工件后入册同一函数体，失败路径
两者皆不发生）；事件 payload 保持契约字段名、行列名走 DDL——各自对齐
各自的权威；`artifact_fingerprint` 指纹替身函数删除，checksum 单一来源 =
规范化 JSON sha256；MinIO 仍未接（`db://` 协议外移时替换，接口不变）。

### 16. [x] R3.12：B08 前端启动（已交付，2026-12-07）

**交付**：`web/`（配方工作台 / Pareto 图 / 实验台 + 数据面，vanilla JS 零
依赖）+ `serve.py` 静态托管 + `/api/{svc}` 反代 + `demo_stack.py` demo
装配器（单一内存存储驱动五个生产服务层原样运行，训练侧走 R3.11 工件链路，
推荐/优化/预测消费同一注册版本）；§16.3 降级提示全落地（健康灯 + severe
拒答卡 + 未校准标注 + 解释 deferred + 剔除披露 + 推荐 severe 披露）；
**推荐 → 一键采纳 → 九态流转**闭环可点。426 → 441 项（web 套件 15 项，
CI 十三套件）。**接线实测修复**：optimization main() predictions→metrics
形状错位（全部候选误判 severe 的真 bug，`prediction_response_to_metrics`
单一适配）；`get_front` 补 rejected/evaluations 披露；端口默认值冲突与
prediction-url 错位修正。
**立场**：反代不吞契约问题；前端显式携带租户/幂等头（不由代理注入）；
demo 存储是内存替身但门禁不弱化；UI 渲染细节人工验收，单测钉传输面契约。

### 17. [ ] 未完成事项总清单（截至 R3.14 · 2026-12-08 汇总）

> 汇集散落在 §5–§16 各轮「遗留替身」与 ITERATION_BACKLOG §6 的全部未完成项，
> 按优先序分四类。此处为唯一待办清单，完成一项即在此勾选并回填出处轮次。

#### 17.1 下一轮接续（R3.14 候选，按推荐优先序）

- [x] **真库写侧接线**（已交付，2026-12-08，R3.13）：migration 006 补
  recommendation.batch_code（契约批次标识第四次无处可放）+ 批次落表端口
  pg_batch_writer（先持久化后广播）+ experiment 按 code 解析采纳并回写 accepted；
  快照/特征集行主键 uuid 化，注册行 FK 解析真实 uuid（snapshot_uuid_of），
  事件/provenance 保持契约 pattern code（口径分流）；DemoStore 登记表强制
  mapping 写侧校验（坏列 demo 即暴露）
- [x] **约束库 T0 重建落表**（已交付，2026-12-08，R3.14）：`datahub/constraint_pool.py`
  生产写入端（`ConstraintPoolWriter` 按 code 幂等 + 内容寻址 `pool_version` +
  形状/公式互逆/无标签字段校验 + pg 列口径预检）+ `generate_candidates`（约束边界与
  blocking 规则确定性重建，uuid5 稳定 id，不从结果反推）；`x_to_formula` 生产反变换
  单一来源；demo 改走写入端，`doe_design` 纳入 `DemoStore._PG_VALIDATED`，读侧
  `DbPoolReader` 端到端可消费。453 → 471 项（datahub 17 + web 1）
- [ ] **B08 后续**：配方工作台表单对接真实导入 CSV（现 demo 固定合成批次）；
  模型卡页面（GET /models/{v}/model-card 契约已有、页面未接）
- [ ] **quality_rule 扩展**：工艺规则 R-05 仅温度下限，工艺边界完整化属规则库扩展
  （R3.7 实测口径遗留）

#### 17.2 遗留替身与硬化项（按服务，生产替换路径已明）

**data-hub-svc（R3.3/R3.6 遗留）**
- [ ] `source_ref` 本地文件读取 → MinIO 对象存储接入
- [ ] 202 任务视图同步执行 → 入 `batch` 队列异步化
- [ ] 幂等键表进程内内存 → 落库跨实例共享（experiment/active_learning 同此项）
- [ ] 血缘去重「先查后插」→ DB 级唯一索引 + 单语句原子化（001 无唯一约束）
- [ ] 跨服务事件消费：真实部署应由事件订阅方回放 `domain_event` 后调 `LineageWriter.consume`
- [ ] `predicted_by`（预测→模型）边待 prediction_log 落库后补推导规则

**experiment-svc（R3.4 遗留）**
- [ ] 实验质量判定引擎接入（data-hub QC 链路补齐后；optimization 已复用 QC 引擎，
  experiment 侧判定尚未接）
- [ ] `recommendation_batch_id` 按 uuid 直存 → 批次 code 解析待补（随批次落表一起做）

**prediction-svc（R3.5 遗留）**
- [ ] 模型工件加载接 MinIO（现 `db://` 走 model_artifact 表，RegistrySurrogate 已接；
  对象存储接入后 `db://` 协议外移，接口不变）
- [ ] OOD 生产检测器（§5.3，现包络两级替身；即保留项 5 之⑤）
- [ ] 解释器 shap-group（现 explain 一律 deferred）
- [ ] `candidate_set_ref` 本地文件 → MinIO
- [ ] 批量任务同步执行 → 入 `batch` 队列

**optimization-svc（R3.7 遗留）**
- [ ] 任务态/前沿进程内 dict → 入 `batch` 队列表
- [ ] 同步执行 → 异步化（契约语义为分钟级异步搜索）
- [ ] `max_runtime_s` 强制（现仅 `max_evaluations` 严格计数）
- [ ] proposer 候选池接 data-hub 历史配方版本 + MinIO
- [ ] predictor HTTP 客户端重试/熔断

**active-learning-svc（R3.8–R3.10 遗留）**
- [ ] 幂等跨实例共享（同 data-hub 项）
- [ ] 推荐批次落表（随 17.1 批次语义对齐一起做）
- [ ] 事件投递 outbox 化（现落库后同事务同步消费；experiment 同惯例）

**web（R3.12 遗留）**
- [ ] UI 渲染细节人工验收（单测只钉传输面契约；未引入 playwright 重依赖）

#### 17.3 保留项 5 剩余（替身口径替换，长期项）

- [ ] ① artifact 校验和：MinIO 字节流哈希（现规范化 JSON sha256，`load_artifact`
  复算已接真——仅差对象存储）
- [ ] ② 影子观察量：重复探测计 prediction_log → 真实请求节拍
- [ ] ③ 灰度分流：阶梯替身 → 真实流量分片
- [ ] ④ C2/T2 中位偏差：合成对拍 → 真实双版本在线对拍
- [ ] ⑤ OOD 两级 severe 拒答替身 → 生产检测器（同 17.2 prediction 项）

#### 17.4 B 系列剩余（一期范围外或挂起）

- [ ] **B10**：权限矩阵细表 + RLS 策略细表测试（P2；迁移断言 A–O 77 条可作回归底座）
- [ ] **B11**：气隙离线包与三层回滚演练（P2）
- [ ] **B13**：剩余工程化——import-linter、OpenAPI diff
- [ ] **B12**：白皮书改写（**卡客户基线确认**）
- [ ] **B14**：多材料体系配置化扩展验证（**卡一期闭环**）
- [ ] B09 事件消费方部署形态（事件订阅服务回放 domain_event）——随 B10/B11 一并考虑

**R3 全程不做**（不可协商）：真实数据接入测试环境、多租户管理 UI、LIMS 对接、
知识图谱、生成模型、GNN、私有 LLM。

## 提交与协作惯例（不可协商）

- 三条一组：代码一条 + 文档同步一条 + 提交号回填一条；一组一推
- 推送前向用户展示改动总览（用户惯例）
- 数据红线：真实配方 / 实测数据 / 模型权重 / 密钥一律不入库（`.gitignore` 与 README「数据红线」）
- 回归不过不算完成；文档不同步不算完成
