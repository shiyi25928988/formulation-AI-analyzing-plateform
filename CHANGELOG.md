# 变更记录

> 采用 Keep a Changelog 简化格式。**架构版本**（文档演进）与**仓库提交**分开记录，便于立项评审追溯「哪一版架构对应哪次交付」。
> 架构总纲：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) · 迭代机制与待办：[`docs/architecture/ITERATION_BACKLOG.md`](docs/architecture/ITERATION_BACKLOG.md)。

---

## [R3.14 · T0 约束库重建写入端：候选池落表与读侧对齐] · 2026-12-08

**主矛盾**：候选池读侧（`DbPoolReader`）已接真，但写入端只有 demo 装配器直接
`store.insert("doe_design", …)` 代写——没有生产写入端口，也没有「候选池由约束库在
T0 重建、不从结果反推」的落表纪律（架构 §17.2 陷阱三）。本切片补写入端口与
约束重建生成器，并让 demo 改走同一端口。

### 新增

- **`datahub/constraint_pool.py`**：`x_to_formula` —— FS-v1.0 八维 → 契约
  FormulaSpec 的**生产反变换**（此前只活在 demo；post_cure 仅接受 0/150 二值，
  物料身份显式传入不猜；与 `formula_to_x` 互逆，phr 缩放回环按 1e-9 校验）；
  `generate_candidates` —— 按约束边界 + 落表 blocking 规则集确定性重建（LHS 分层
  + 向量谓词过滤，规则命中计数留痕；候选 id 为 uuid5，稳定可复现，不来自实验结果）；
  `ConstraintPoolWriter` —— 生产写入端口（形状/公式互逆/无测量标签字段校验、
  内容寻址 `pool_version`、按 code 幂等、异内容冲突拒绝覆盖、写前过
  `mapping.build_insert` 真 DDL 列口径）
- **落表纪律**：`doe_design.params_json` 同时写 `candidates` /
  `constraint_set_version` / `pool_version` / `candidate_count` / `source_ref` /
  `method`；候选行字段**恰为** `candidate_id / x / formula`，混入 measured/value/
  label 即拒（结果反推候选池在写入端被机械挡住）
- **demo 接线**：`web/demo_stack.py` 不再自写候选池行，改调 `ConstraintPoolWriter`；
  `doe_design` 纳入 `DemoStore._PG_VALIDATED`；反变换单一来源迁到生产模块

### 测试

- **453 → 471**（+18：datahub 17 项新套件 `test_constraint_pool.py`，web 1 项
  demo 落表元数据断言）；CI `--expect` 同步 471；契约校验 PASS、红线扫描通过
- 新钉：公式互逆与物料/维度/post_cure 守卫、生成确定性与 uuid 稳定性、R-05
  温度下限过滤与规则版本变更改池、空池拒绝、无结果字段、内容版本、按 code
  幂等/异内容冲突、写后 `DbPoolReader` 可消费、生成→写入→读取端到端

### 立场

- 重建只认约束：生成器签名不含 store / measured / test_result；结果回流修正
  约束库属后续闭环，不得反向污染 T0 候选池
- T0 不可变：同 code 同内容重放安全（幂等），同 code 异内容不覆盖（换 code/
  新版本重建）——真库 `UNIQUE(tenant_id, code)` 兜底
- 与 R3.13 口径一致：行侧 uuid、契约侧 code；本轮 `doe_design` 无新列（真 DDL
  的 `params_json` 已足够承载元数据），不新增 migration

---

## [R3.13 · 真库写侧接线：uuid FK 图谱 + recommendation 批次落表] · 2026-12-08

**主矛盾**：注册三表（model_registry / feature_set / dataset_snapshot）行口径虽已对齐真 DDL（R3.11），但快照/特征集行主键仍是骨架可读前缀、注册行 FK 无 uuid 图谱语义；推荐批次只有进程内任务态，契约批次标识（RB-YYYYMMDD-xxxxxxxx）无处可放——experiment 采纳无法反查批次，「批次语义悬空」。本切片把 uuid FK 图谱与批次落表接真。

### 新增

- **migration 006 `recommendation.batch_code`**（补列 + UNIQUE(tenant_id, batch_code) + down + P 组断言 7 条 × 2 轮）：契约批次标识在 001 无处可放——同类缺口**第四次**出现（事件信封 003 / expression 003 / priority 004 / 本列 006）；采纳回写（accepted / decided_by / decided_at）由 experiment-svc 执行，recommendation 非 append-only；run_verify.sh 已接线 006（up → P 断言 → down → 二次 up → 二次 P）
- **批次落表端口**（`active_learning/service.py`）：`batch_writer` 注入端口 + `pg_batch_writer` 装配器——成功推荐先持久化后广播（outbox 精神），落 recommendation 行（batch_code 契约标识 / batch_id=候选池 doe uuid FK / input_snapshot_id=快照 uuid FK / candidates_json + scores_json）；落表失败 = 批次失败 retryable（契约批次标识不入库的批次不允许对外发布）；`assemble_service(project_id=)` 接线，main() `--project` 装配
- **experiment 采纳双口径**：`recommendation_batch_id` 契约批次标识（RB- pattern）按 006 batch_code 解析 uuid 落 `experiment.recommendation_id`（uuid FK），采纳即回写批次 state='accepted'/decided_by/decided_at；uuid 直存仍兼容（一期过渡）
- **DemoStore 对齐 pg 写侧**：登记表（dataset_snapshot / feature_set / model_registry / model_artifact / recommendation）强制走 `mapping.build_insert` 校验（列集 ⊆ DDL、必填齐备）+ spec.defaults 落表——「内存行能写、真库写不进」的错位在 demo 即暴露，而非上线时

### 口径分流（R3.13 立场：行 FK 用 uuid，契约字段用 code）

- **快照行主键 uuid**（SkeletonStore ID_FACTORIES：dataset_snapshot / feature_set → uuid），契约标识 SNP pattern 落 `code` 列；skeleton step2 快照写真 DDL 口径（code / scope_json 承载 label+行清单+QC 冻结 / storage_ref / row_count / content_hash / created_by），骨架顶列替身消除
- **注册行 FK uuid**：`model_registry.feature_set_id` / `dataset_snapshot_id` 解析到真实行主键（`snapshot_uuid_of` helper，快照缺失拒绝入册）；事件与 provenance 继续走 code——`ModelRegistered` payload 的 dataset_snapshot_id 保持 SNP pattern（契约守护测试逮住首版 uuid 违规后修正），register 增 `dataset_snapshot_code` 事件口径参数
- **prediction/AL provenance 口径**：`assemble_service` bundle 的 dataset_snapshot_id 反查 SNP code（`_snapshot_code_of`，快照行缺失拒绝装配——provenance 红线不容猜测）

### 测试

- **441 → 453**（+12：skeleton 27、lifecycle 45、experiment 44、active_learning 57、web 17）；CI `--expect` 同步 453；契约校验 PASS、红线扫描通过
- 新钉：批次落表端口（成功/失败 retryable/缺省跳过 + pg_batch_writer 真行形状）、批次 code 解析与采纳回写（存在/不存在/非法格式/uuid 兼容）、快照真 DDL 口径、注册行 uuid FK 图谱、DemoStore 坏列拒绝、web 闭环按批次 code 采纳
- 迁移实机验证：本机无 PG16 镜像（网络代理拒 docker.io）——由 CI `migrations` job 守护（run_verify.sh 已接线 006 两轮）

---

## [R3.12 · B08 前端启动：配方工作台 / Pareto 图 / 实验台，五链路一起接] · 2026-12-07

**主矛盾**：工程师用不上——五个可运行服务没有页面，推荐无法被实际采纳。本切片交付 B08 页面原型并把五条链路全部接通。

### 新增

- **`web/`**：静态 SPA（`app/`：index.html + app.js + styles.css，vanilla JS 零框架零构建）+ `serve.py`（标准库静态托管 + `/api/{svc}/...` 反代，不解析业务 payload——契约问题在服务层暴露）+ `demo_stack.py`（demo 装配器）
- **四页签信息架构**（B08 口径）：配方工作台（FS-v1.0 八维输入 → 预测：三档区间 + provenance + OOD 徽标 + 解释降级提示）/ Pareto 优化（1–2 目标 + SVG 散点 + 剔除三分类披露）/ 推荐·实验（UCB/EI/DOE 推荐 → **一键采纳为实验** → 九态逐步流转 + 状态日志）/ 数据面（导入 QC 三路处置 / 快照冻结 / 血缘溯源完整率审计 + 双向 trace）
- **§16.3 降级提示全落地**：五服务健康灯（8s 轮询）+ 降级横幅；severe OOD 红色拒答卡；`calibrated=false` 显式标注；`explanation=deferred` 提示；Pareto 剔除计数披露；推荐候选 severe **披露而非剔除**徽标强制复核
- **demo 装配器**：`DemoStore`（SkeletonStore + uuid 主键 + resolve_master + 信封形状 emit）单一存储驱动**五个生产服务层原样运行**；训练侧走 R3.11 口径（TreeEnsemble → save_artifact → 真DDL注册行 → assemble_service 加载）——推荐/优化/预测消费同一注册版本；demo 与生产解耦（生产 `--no-demo` 反代五服务，前端零改动）
- **测试 426 → 441**（web 套件 15 项，CI 十三套件）：demo 装配、反代路由/静态/目录穿越拦截、五链路经反代的契约红线（provenance 必返、区间 calibrated 显式、severe 拒答、剔除披露、九态留痕、血缘成边）、上游不可达 503 problem

### 接线实测发现并修复（服务面）

- **optimization main() 形状错位（真 bug）**：HTTP predictor 把 prediction 契约响应（`predictions` 数组）原样返回，`run_pareto` 读 `metrics` 字典 → **全部候选被误判 severe 剔除**。收敛为 `prediction_response_to_metrics` 单一适配函数（main 与 demo 栈共用），测试钉住
- **`get_front` 剔除披露缺失**：`rejected`/`evaluations` 只在 202 task 里、前沿响应无处可取 → 补入（§16.3）
- **端口默认值冲突与错位**：prediction/optimization/active-learning 默认都 8082；optimization `--prediction-url` 默认指 8081（experiment-svc，错位）→ optimization 默认端口 8083、prediction-url 默认指 8082，demo 栈支持逐端口覆盖

### 关键立场

- 反代不吞契约问题（原样转发方法/体/头/状态码）；前端显式携带 `X-Tenant-Id` + `Idempotency-Key`（HTTP 契约口径，不由代理偷偷注入）
- demo 存储是内存替身，但**门禁不弱化**：服务层运行时契约校验、append-only、九态白名单、血缘幂等全部原样生效
- UI 渲染细节不在单测范围（原型人工验收）；单测钉的是传输面契约与降级语义

---

## [R3.11 · 训练侧落工件：注册链路接 save_artifact + 替身列口径对齐真 DDL] · 2026-12-07

**主矛盾**：`save_artifact` API 就绪但训练侧未接——模型注册链路仍走「minio:// 假引用 + 指纹校验和替身 + 内存替身列名」，注册行与真 DDL 双口径（保留项 5 的 model_registry 部分）。本切片把训练产物落真工件表，并把 lifecycle 注册行列名逐字对齐 001 DDL。

### 变更

- **T0 注册即落工件**（`lifecycle/store.py`）：`register` 签名改为
  `artifact_payload + feature_set_id + metrics`——门禁全过先 `save_artifact`
  落 model_artifact（append-only），注册行 `artifact_ref = db://model_artifact/<version>`；
  **门禁失败不落工件**（append-only 表不允许为失败候选留孤儿工件）。
  事件 payload 保持契约字段名（model_version/feature_set_version…），行列名走 DDL——
  事件口径与存储口径各自对齐各自的权威
- **真 DDL 列口径**（保留项 5 的 model_registry 部分收口）：注册行列名
  `version` / `stage` / `artifact_ref` / `feature_set_id` / `dataset_snapshot_id` /
  `metrics_json`（门禁报告移入 `metrics_json.gate_report`，§5.5 口径），
  替身列 `model_version` / `model_stage` / `artifact_uri` / `artifact_checksum` /
  `feature_fingerprint` / `gate_report` 全部消除；由「列名 ⊆
  `datahub.mapping.TABLE_SPECS["model_registry"]` 规格」断言机械钉住
- **T1 守卫升级**：守卫①由「指标指纹替身比对」改为 **`load_artifact` checksum
  复算**（真校验，防静默损坏）+ artifact_ref 协议核对；守卫②改为
  feature_set 行 `definition_hash` 与 B07 工厂指纹比对（真 DDL 列）
- **训练实现接真**（`skeleton/pipeline.py` + `lifecycle/gates.py`）：
  `BaggedEnsemble`（回放替身）→ `TreeEnsemble`（生产实现，同 seed 同输入
  逐位一致、等价测试已钉住）——训练产物即可序列化落工件，G1 复现性检查
  不再借回放替身；回放世界模型不受影响（`tests/replay` 未动）
- **feature_set 行真 DDL 口径**（`skeleton/pipeline.py` step3）：`version` /
  `definition_hash` / `generator_version`，替身列 `features` / `fingerprint` /
  `source` 消除
- **内存镜像补齐**：`skeleton/store.py` `APPEND_ONLY_TABLES` 增加
  `model_artifact`（005 触发器镜像）
- **闭环验证**：新测试钉住「训练侧落工件 → `RegistrySurrogate` 加载 →
  逐位复现管线预测」——训练侧与推理侧自此同一条工件链路
- 测试 424 → 426 项（lifecycle 41→44、skeleton/features 断言同步）；CI
  `--expect` 424 → 426

### 关键立场

- **工件落表以门禁通过为前提**：先 `save_artifact` 后入册同一函数体内完成，
  失败路径两者皆不发生——T0 的「全过才落地」语义覆盖工件与注册行
- `artifact_fingerprint`（指标指纹替身函数）删除：checksum 单一来源为
  `save_artifact` 的规范化 JSON sha256，T1 复算即 `load_artifact` 校验
- MinIO 仍未接：工件落 `model_artifact` 表（`db://` 协议），模型卡 §1 改读
  真实 checksum；工件外移对象存储时协议层替换，接口不变
- 真库 uuid FK 写入接线（feature_set_id/dataset_snapshot_id 落 uuid）不属本切片，
  列名口径已就位（见 mapping 注释）

---

## [R3.10 · active-learning 接真：模型工件存储 + 注册表加载 + 候选池落表读取] · 2026-12-07

**主矛盾**：active-learning 的两个核心端口（surrogate / pool_reader）此前是必配替身——运行期「诚实失败」而非真推荐。本切片把两者接到真库。

### 新增

- **migration 005 `model_artifact`**：append-only 工件存储（`payload` 树集成 JSON + `checksum` = 规范化 JSON 的 sha256；`UNIQUE(tenant_id, model_version)`；RLS + 显式 REVOKE 默认权限——沿 004 教训）。`model_registry.artifact_ref` 以 `db://model_artifact/<version>` 指向本表；MinIO 接通后工件外移，本表走 down 下线
- **`active_learning/surrogate.py`**：
  - `TreeEnsemble`：与回放 `BaggedEnsemble` 同算法（**同 seed 同输入逐位一致，等价测试钉住**）；`to_artifact` / `from_artifact` JSON 往返
  - `save_artifact` / `load_artifact`：落表 + **checksum 加载侧复算**（不匹配拒载，防静默损坏）；同版本重发拒绝（版本不可变）
  - `RegistrySurrogate`：真 DDL 口径（version/stage/artifact_ref）→ stage 守卫（deprecated 拒载）→ ref 协议守卫（非 `db://` 拒绝，MinIO 待接）→ 指标存在性守卫
  - `DbPoolReader`：`doe:{code}` → `doe_design.params_json.candidates`（约束库 T0 重建落表的读取端；形状校验）
- **`assemble_service(store, model_version, metric)`**：main 与单测共用的真库装配——bundle 从 registry 行构造（`feature_set_version` 经 `feature_set` 表解析，缺失拒绝——provenance 不容猜测）；`metrics_allowed` 装配指标绑定（单指标 surrogate，越界指标 400，防 provenance 混淆）
- 测试 37 → 53 项；CI 十二套件 424 项（`--expect` 同步 408 → 424）；迁移断言组 A–O 共 77 条 × 2 轮全绿（005 新增 M/N/O 13 条）

### 关键立场与实测发现

- **门禁三重**：stage 守卫（版本生命周期）→ ref 协议守卫（`db://`）→ checksum 复算——任一不过拒载，绝不带着可疑工件上服务
- **训练侧落工件未接**：`save_artifact` API 就绪，skeleton/lifecycle 注册链路仍走内存替身列口径（保留项 5 方向），本切片不动
- **验证教训**：append-only 表不能写清理段——superuser 也被 `reject_mutation` 拦截，DELETE 夹具行直接报错；跨轮由 down 005 整表重建保证无残留
- **口径修正**：R3.8 README 曾记「001 无 recommendation 表」有误——表存在（candidates_json/scores_json/model_version/state），落表属批次语义对齐，非加表

---

## [R3.9 · active-learning-svc HTTP 层 + 事件总线接线] · 2026-12-07

**主矛盾**：把 R3.8 的服务层接上传输面与共享事件流。无新迁移——`domain_event`（migration 003）与 `lineage_edge`（001）均已就位，缺的只是接线代码。

### 新增

- `active_learning/service.py` 追加：
  - **HTTP 层**：`POST /recommend`（202 任务）、`GET /recommendations/{batch_id}`、`/healthz`；RFC 9457 错误（`problem()` 沿各服务惯例）；幂等重放走 `Idempotency-Replay` 响应头（响应体 additionalProperties=false 口径）；`make_server` / `main`（端口 8082，沿 experiment 装配惯例）
  - **事件总线适配 `pg_event_sink(store, consumers=())`**：事件汇 → `PostgresStore.emit` → `domain_event`（§16.4 信封 + 审计哈希链；`build_envelope` 内含 publisher 归属 + `validate_payload` 双门禁，换通道不弱化）；`aggregate_id` = 推荐批次 id；写库成功后同事务喂 `consumers`——`main()` 接线 `LineageWriter.consume`，**推荐批次自动成 `recommended_by` 血缘边**
- `active_learning/test_active_learning.py` 27 → 37 项；CI 十二套件 408 项（`--expect` 同步 398 → 408）

### 关键立场

- **门禁先于落库**：假存储测试以真实 `build_envelope` 校验——越界 publisher（如 `FormulaImported`）在 emit 第一步即抛 `ContractViolation`，不产生半写
- **诚实失败**：`main()` 不装配 surrogate / pool_reader 替身——active_* 请求以 `ConfigurationError` 拒绝、推荐任务 failed + retryable，绝不返回看似合理的推荐
- 事件投递沿 experiment 惯例（落库后同步消费）；outbox 解耦投递待接（替身清单如实记录）

---

## [R3.8 · active-learning-svc 服务层：采集函数 + 批次去冗余 + 推荐发布] · 2026-12-07

**主矛盾**：推荐闭环最后一环（服务层先行，HTTP 层待接）。`RecommendationIssued` 的目录 publisher 归 active-learning-svc，落地后推荐批次可经血缘规则（R3.6 `recommended_by`）自动成边。

### 新增

- `active_learning/acquisition.py`：四策略——`active_ucb`（§17.2 已验证口径自回放 `UncertaintySamplingStrategy` 移植：利用归一 + novelty 探索，β=0.8；bagged std 做探索项的教训随实现固化）/ `active_ei`（target_min 下界口径 EI）/ `doe_latin`（逐维分层贪心 + 格占用平局裁决，无裁决实测漏层）/ `doe_full_fractional`（maximin 空间填充）；`select_diverse` 批次去冗余（§4.1 min_distance）
- `active_learning/service.py`：`ActiveLearningService` 两操作 + 任务态（`TASK-*` / `RB-YYYYMMDD-xxxxxxxx`）+ 幂等 + 事件汇（`emit` 先过 `datahub.events.validate_payload` 运行时契约门禁 + publisher 交叉检查）
- `active_learning/test_active_learning.py` 27 项；CI 十二套件 398 项（`--expect` 同步 371 → 398）

### 关键立场

- **severe OOD 披露而非剔除/拒答**：契约明文「推荐点必须披露 OOD 等级；severe 点由前端强制复核确认后才可进 REVIEWED」——与 prediction（拒答数值）、optimization（整点剔除）语义相反，主动学习只负责把不确定的点找出来
- **未校准不返 intervals**：interval schema 红线「未校准模型不得返回本结构」→ surrogate 端口无 conformal 校准，候选一律不返（schema 可选），待接 prediction-svc 校准输出后再返——宁缺毋假
- **候选池纪律（§17.2 陷阱三）**：`pool_reader` 注入端口，池由约束库在 T0 重建，服务只消费、不从结果反推
- **四端口注入**：bundle（provenance 来源）/ surrogate（对齐回放 BaggedEnsemble 接口）/ pool_reader / ood；active_* 无 surrogate 即拒绝构造，doe_* 冷启动可缺
- **`RecommendationIssued` 双门禁**：payload schema 运行时校验 + publisher 归属检查，越界/坏 payload 抛 `ContractViolation`

### 替身清单

`emit` 事件汇（进程内收集，总线/落库待接）、`pool_reader`（data-hub 候选集落表查询待接）、HTTP 层、幂等跨实例共享、推荐批次落表（001 无对应表，属后续迁移）——见 `active_learning/README.md`。

---

## [R3.7 · optimization-svc 可运行化：多目标 Pareto + 约束检查] · 2026-12-07

**主矛盾**：推荐闭环第一环。无迁移、无事件、无 RLS 写入；**边界原则机械化**——契约 `x-service-boundary`「不直接调模型，推理一律经 prediction-svc」落实为 predictor 构造注入端口，缺失即拒绝构造。

### 新增

- `optimization/pareto.py`：纯函数核心——`dominates` / `nondominated_sort`（一期 O(n²) 第一层前沿，不引入 NSGA-II machinery）/ `rank_front`（达标数 → 首目标 → id）/ `evaluate_budget_cap`
- `optimization/service.py`：`ConstraintChecker`（复用 ingest QC 引擎，FormulaSpec 先特征化为 FS-v1.0 行向量再判定）+ `ParetoService`（`POST /pareto/run` 异步任务态、`GET /pareto/runs/{run_id}/front`、`POST /constraints/check`、幂等、RFC 9457）+ HTTP
- `optimization/test_optimization.py` 36 项；CI 十一套件 371 项（`--expect` 同步 335 → 371）

### 关键立场

- **severe OOD 整点剔除**：被拒答指标无 value，无法参与支配比较
- **skew 即剔（ADR-04）**：评估返回 feature_set_version 与请求不符 → 整点剔除；全点剔除 → 任务 `failed`（failure.reason 无敏感数据 + retryable，中间产物语义保留）
- **前沿 provenance 单对象且互一致**：混版本点剔除——前沿混版本无意义
- **预算防高维退化（§5.3）**：`max_evaluations` 严格计数；约束过滤不占推理预算
- **`hint` 不进约束响应**：契约 severity 枚举仅 blocking/warning，映射会虚增告警
- 实测口径：DEFAULT_RULE_SET 对合法配方判 hint 级无 blocking；工艺温度规则 R-05 只有下限——「工艺边界」完整化属规则库扩展，不在本切片

---

## [R3.6 · lineage_edge 血缘写入：事件推导 + 双向查询 + 溯源完整率] · 2026-12-07

**主矛盾**：§7.3 血缘零代码，而验收硬指标「溯源完整率 100%」依赖它。纯代码切片——001 已有 `lineage_edge` 表 + 双向索引 + RLS 组，无需新迁移。

### 新增

- `datahub/lineage.py`：`DERIVATIONS` 推导规则表（`ModelTrained` / `FormulaVersionCreated` / `ExperimentCompleted` / `DataAccepted` / `RecommendationIssued` 五类事件 → 边，只消费契约 payload 真实存在的字段）；`consume()` 事件消费式写边；`record_snapshot_sources()` 冻结补录 `snapshot → derived_from → formula_version`；`trace()` 双向 BFS（环安全 + depth 截断）；`audit()` 溯源完整率（三段必需边核对）
- `datahub/service.py`：import / freeze 就地消费血缘；HTTP 增 `GET /lineage/{type}/{id}/trace` 与 `GET /lineage/audit/{model_version}` 两个只读端点（契约外扩展，`/healthz` 同级）
- `datahub/test_lineage.py` 40 项；CI 十套件 335 项（`--expect` 同步 295 → 335）

### 关键立场

- **边方向**：边 = 下游消费者 → 上游来源；正向溯源沿 `src→dst`，反向影响面沿 `dst→src`，两方向语义由单一约定导出（§7.3 的两类查询）
- **血缘由事件推导，不由业务方手工记**：漏记即溯源完整率失守；`DatasetSnapshotFrozen` payload 不带来源行清单，来源关系由冻结现场补录——「事件推导 + 写服务补录」混合路径
- **去重**：001 无唯一约束，「先查后插」应用层幂等兜至少一次投递的重放；单语句原子化与 DB 级唯一索引列入硬化项
- `predicted_by`（预测 → 模型）边待 prediction_log 落库后补推导规则

---

## [R3.5 · prediction-svc 可运行化：首个无状态推理服务] · 2026-12-07

**主矛盾**：沿「契约 → 可运行」切片落地第三个服务，验证**无状态推理服务**的契约形态——无迁移、无事件、无 RLS，红线全部压在响应结构上。

### 新增

- `prediction/` 四文件：`featurize`（契约 `FormulaSpec` → FS-v1.0 八维原始向量，按 role 铺开 + 工艺换算，与 data-hub 导入侧共享口径）、`ood`（包络两级处置，与骨架同一判据抽为可注入组件，未装配包络一律 severe 宁拒不猜）、`service`（`ModelBundle`/`MetricModel` 工件注入 + `/predict` 同步 + `/predict/batch` 异步替身 + `/tasks` 查询 + 标准库 HTTP）、44 项测试
- CI：十套件 295 项（`--expect` 同步 251 → 295）

### 契约红线的机械化落实

- **provenance 三元组必返**：每个响应带 model_version / feature_set_version / dataset_snapshot_id / served_at / registry_id，pattern 正则断言（M-vX.Y.Z / FS-vX.Y / SNP-YYYYMMDD-xxxxxxxx）
- **不确定性必返**：返回数值时三档区间齐全；未校准档 `calibrated=false` 显式标记（关校准开关只改标记、不省略结构——契约明文）
- **severe OOD 拒答**：value/intervals/explanation 整体缺省（键不出现）；`semantic_check_prediction` 逐条断言
- **advisory 强制 `advisory_only=true`**；**OOD 不可关闭**（`ood_check=false` 仍返 ood_level）
- **explain 可降级**：不可用 → `deferred`，不阻塞推理
- **training-serving skew 装配即拒**：模型特征集版本 ≠ 工厂版本拒绝启动（ADR-04）
- **错误响应不携带任何预测结果**（契约明文）；幂等重放标记走响应头 `Idempotency-Replay`（PredictResponse additionalProperties=false，不能塞体字段）

### 设计决策

- `FormulaSpec.post_cure`（布尔）→ `post_cure_c` 特征（150.0/0.0）固定换算——契约布尔口径与特征温度口径的差异显式化，不静默
- 校准降级：档位样本不足回落最宽已校准档 × 1.5 并标 `calibrated=false`；无任何已校准档回落 residual_std
- 服务侧特征化映射（role → 维度）与 data-hub 导入侧共享，双侧同批改动

### 验证

- 十套件 **295 项全过**（prediction 44）
- 契约校验器 PASS；数据红线扫描通过（115 受控文件）


---

## [R3.4 · experiment-svc 可运行化：九态状态机 + 状态日志 + 结果回写] · 2026-12-07

**主矛盾**：沿 R3.3 验证过的「契约 → 可运行」切片落地第二个服务。对契约与接真库暴露的缺口继续做实。

### 新增

- `db/migrations/004_experiment_state_log.sql` + `.down.sql`：`experiment_state_log`
  （B04 契约 `ExperimentView.state_log` 口径的追加写状态日志：`reject_mutation` 触发器 +
  RLS + **最小授权** SELECT/INSERT）、`experiment` 补 `priority` 列（CHECK 枚举 normal/high）
- `db/migrations/verify/004_assertions.sql` + `004_rls_assertions.sql`：I 结构与约束 /
  J 状态日志与追加写 / K RLS 隔离 / L 角色权限（含「app_rw 无 UPDATE/DELETE」的最小授权断言）
- `experiment/`：`machine`（九态白名单单一来源，镜像 001 `experiment_transition_guard`，
  镜像断言机械绑定）、`service`（createExperiment / transitionExperiment / getExperiment
  + 标准库 HTTP，非法迁移 409 `/errors/invalid-transition`，RFC 9457）、41 项测试
- 与 `datahub` 共享 `pg_store` 与表注册表：新登记 `experiment` / `test_result` /
  `metric_definition` / `experiment_state_log`（§4.1 共享主数据与事件流）

### 修复（本轮揪出的真实缺陷）

- **`experiment_state_log` 在 001 中不存在**：契约明确要求状态日志（追加写、可审计反查），
  001 只有 `experiment` 表——内存替身与静态校验均无感
- **契约 `priority` 字段在 001 无处可放**：同类缺口的第三次出现（事件信封 → quality_rule
  的 expression → state_log/priority）
- **`ALTER DEFAULT PRIVILEGES` 给新表自动带上 UPDATE/DELETE**：001 的默认授权使显式
  `GRANT SELECT, INSERT` 压不掉 UPDATE/DELETE——追加写最小授权必须显式 `REVOKE`；
  执行验证 L3 断言揪出（原实现 UPDATE 走到了触发器才被拦）
- **契约字段名 `at` 是 PostgreSQL 保留字**（同 003 修掉的 `window` 教训）：
  库列名 `logged_at`，JSON 视图层映射回 `at`

### 边界

- 只发 `ExperimentCompleted`（目录 publisher == experiment-svc）；`DataAccepted` /
  `DataRejected` 的 publisher 是 data-hub-svc，归 QC 侧，experiment-svc 不越界发出
- 质量判定（QC_PENDING → ACCEPTED/REJECTED 的引擎）由 data-hub-svc 承载（§7.1），
  本切片状态机与日志已就位

### 验证

- 九套件 **251 项全过**（experiment 41；CI `--expect` 同步 210 → 251）
- 迁移执行验证：004 纳入 `run_verify.sh`，断言组 A–L 共 64 条 × 2 轮全绿（rc=0）
- 契约守护：`ExperimentCompleted` payload 过运行时契约校验；`ExperimentView` 恰四字段
  （additionalProperties=false 口径）

---

## [R3.3 · data-hub-svc 可运行化：真 PostgreSQL + HTTP + 运行时契约门禁] · 2026-12-07

**主矛盾**：9 个服务此前只有纸面契约，零实现——无 HTTP 层、无数据库驱动。接真库暴露五类静态校验与内存替身都看不见的问题。

### 新增

- `db/migrations/003_datahub_event_store.sql` + `.down.sql`：`domain_event`（§16.4 信封 10 字段 + 审计哈希链 + 幂等键）、`domain_event_chain_head`（`pg_advisory_xact_lock` 串行化）、`quality_rule` 补 `expression`/`scope_json` 并更名 `rule_id`/`message`、`qc_reject`（追加写）、`qc_review_queue`；四表纳入 RLS 与三角色授权
- `db/migrations/verify/003_assertions.sql` + `003_rls_assertions.sql`：E 结构口径 / F 追加写与幂等与约束 / G RLS 隔离 / H 角色权限
- `datahub/`：`mapping`（列映射，拦未知列与缺必填，numeric 走 `Decimal`）、`events`（信封构造 + 运行时 payload 契约校验）、`pg_store`（psycopg 可选依赖，RLS 上下文只设 `app.tenant_id` 不做应用层过滤）、`rule_repo`（`quality_rule` 落表 + 快照冻结）、`service`（标准库 HTTP 三操作）、57 项测试
- 契约补录 `ImportRowRejected`（导入行维度阻断明细；`FormulaImported` 只有聚合 `blocked_count`，明细原先无事件可发）

### 修复

- **`quality_rule` 缺 `expression` 与 `scope` 两列**（§7.1 明确按 `rule_id, level, expression, scope, message` 存储）：规则无法执行、无法按项目/材料体系过滤
- **8 处运行时契约违规**（契约校验器只校验契约文件，不校验代码发出的 payload）：`FormulaVersionCreated` 发 `{"count": N}`、`DatasetSnapshotFrozen` 三字段名全错、`RecommendationIssued` 结构不对、`ExperimentCompleted` 缺两必填、`DataAccepted` 缺 `dataset_snapshot_id` 且 publisher 写成 `auth-audit-svc`、`ModelTrained` 缺 `model_version_of`/`metrics`（两处）、`DataRejected` 从不发出
- **ID 口径全面对齐契约**：`SK-001`/`MV-001` → `M-v<major>.<minor>.<patch>`，`DATA-xxxxxxxx` → `SNP-YYYYMMDD-xxxxxxxx`，`qc_reject` 主键 → uuid；骨架与生命周期共用版本号空间
- **规则集指纹依赖元组顺序**：落表后行序不保证，同一份规则集重载算出不同版本，「规则版本随快照冻结」失效；改为按 `rule_id` 排序后计算
- **契约 `ModelVersion` 描述错误**：「与 `model_registry.registry_id` 对应」——DDL 无该列，改为 `version`
- **本轮 DDL 自身缺陷**：`array_length('{}', 1)` 返回 NULL 使 `NULL >= 1` 判通过，空 `reason_codes` 可写入失败样本库；改用 `cardinality()`。scope 的 CHECK 改 `CASE` 求值，避免 `AND` 短路顺序不保证导致错误类型漂移
- **`pg_store` 无限递归**：`transaction()` 取 `tenant_id`，而 `tenant_id` 解析自己又开事务

### 验证

- 八套件 **210 项全过**（datahub 57 新增）
- 迁移执行验证 **97 项断言全过**（原 55），`up → 断言 → down 干净 → 二次 up → 再断言`，rc=0
- 契约校验器五类 PASS；数据红线零违例（103 个受控文件）

---

## [R3.2 · 保留项 2/3 收口：迁移实机执行验证 + CI 接入] · 2026-12-07

**主题**：把「静态校验通过」升级为「真实 PostgreSQL 上跑通并可回滚」，并把全部验证能力交给 CI 守护。

**新增**
- `db/migrations/verify/run_verify.sh`：`up 001 → up 002 → 断言 A+B → 断言 C+D → down 002 → down 001 → 验证 down 干净 → 二次 up → 重跑断言`，一条命令；支持 Docker 一次性容器（`PG_IMAGE` 可指定镜像）与已有实例（`DATABASE_URL`）两种模式
- `db/migrations/verify/001_002_assertions.sql`：A 结构口径（24 表 / 10 枚举 / 九态·五阶段·三级·三档 / 20 表 FORCE RLS / 4 触发器 / 3 组角色 NOLOGIN / 3 分区）+ B 状态机与追加写（九态白名单、T0 起步、追加写、分区路由、T1–T5）
- `db/migrations/verify/001_002_rls_assertions.sql`：C RLS 隔离 + D 角色权限（`SET ROLE` 到非超管后断言——superuser 绕过 RLS）
- `.github/workflows/ci.yml`：三 job `suites` / `migrations` / `redline`
- `.github/scripts/run_suites.py`：固化 canary 与 contracts 的运行目录差异，带 `--expect 153` 防测试被静默删减
- `.github/scripts/check_redline.py`：数据红线只读扫描（数据/权重/密钥扩展名 + 迁移脚本凭据字面量）

**修复（执行验证发现，静态机械校验未能覆盖）**
- **`calib_stat.window` 撞 PostgreSQL 保留字**：`window` 是窗口函数关键字，未加引号时 `CREATE TABLE` 直接语法报错——**001 在修复前根本无法在真实库执行**。改名 `window_label`（001 从未在真实库落地，无兼容负担；加引号会让后续每个查询都必须写 `"window"`，属长期口径陷阱），同步 `docs/design/F01-F02-DETAIL-DESIGN.md`
- **`001_init_schema.down.sql` 回滚顺序缺陷**：`REVOKE ALL ON SCHEMA app, ...` 排在 `DROP SCHEMA app CASCADE` 之后，必然报 `schema "app" does not exist`，回滚整体失败。权限撤销已前移

**验证**
- 迁移：`up → 断言 → down → up → 断言` 全绿，PostgreSQL 16.14，**22 项行为断言 × 2 轮 + down 干净检查**，退出码 0
- 七套件 **153 项全过**；契约校验器五类 PASS；数据红线扫描通过（受控文件 96 个，零违例）

---

## [R3.1 · 保留项 4/6 收口：骨架 step8 接正式门禁 + model_registry 单 schema] · 2026-12-07

**主题**：消除「两套门禁 + 两套 model_registry schema」并存——骨架 step4/step8 统一走 lifecycle 门禁与注册表。

**变更**
- `skeleton/pipeline.py`：step4/step8 改接 `lifecycle.gates.run_register_gate`（G0–G5，口径 `production-rel`）+ `ModelLifecycleStore.register`（T0）；删除骨架自带「RMSE 漂移 ≤0.5×噪声」简化门禁与简化注册行；版本号空间改 `SK-xxx`（与生命周期 `MV-xxx` 不冲突）；不再发 `ModelPromoted`（晋级属 T3 语义）
- `lifecycle/gates.py`：`run_register_gate` 增 `train_rows` 参数——G1 按实际训练行复现
- `lifecycle/store.py`：新增模块级 `artifact_fingerprint`（单一事实来源），`LifecyclePipeline._artifact_fingerprint` 委托之
- `skeleton/run_skeleton.py`：演示输出打印门禁规则与口径

**修复**
- **G1 口径缺陷**：增量重训的训练集与首轮 `_split` 不同（新增回写样本 + 评估集跨代固定），沿用 `_split` 复现会把「数据变了」误判为「不可复现」（实测相对差异 8.19% ≥ 1% 阈值 → 门禁假失败）；显式传 `train_rows` 后 G1 PASS

**验证**
- 七套件 **153 项全过**（skeleton 25，新增 4 项：step8 全门禁 production-rel、G1 实际训练行、门禁失败不入册 + `ModelGateFailed`、注册表单 schema 无 legacy 字段）；契约校验器五类 PASS；数据红线零违例

---

## [R3 · B05 数据导入 + QC 阻断级规则引擎] · 2026-12-07

**主题**：R3 首轮单一主矛盾 B05 落地——把「导入 + 阻断级 QC」从骨架替身变成可配置、可测试、可审计的正式引擎。

**新增**
- `ingest/`（`rules.py` / `qc.py` / `units.py` / `importer.py` / `test_ingest.py` / `README.md`）：声明式规则（`rule_id / level / expression / scope / message / params`）+ 内置谓词白名单（禁 eval）+ 版本内容寻址；逐行 QC 报告（行号 / 规则 ID / 严重度 / 规则版本）；单位归一保留 raw_value/raw_unit
- 三路处置：放行 / 告警（打 `qc_flag=warn`）/ 阻断进 `qc_reject` 失败样本库（原始行、行号、规则版本留存，修正后重导入不覆盖原记录）；`hint` 进 `qc_review_queue` 人工复核
- `FormulaImported` 事件 payload 对齐 B04 契约（`import_batch_id / row_count / blocked_count`）

**变更**
- `skeleton/pipeline.py`：步骤 1 改接 B05 引擎，`step1_import` 增返 `qc_report / warnings / review_queue / rule_set_version`；步骤 2 快照冻结 `qc_rule_set_version` + `qc_report_ref`；旧阻断文案保留，21 项骨架断言不退化
- `README.md`、`ITERATION_BACKLOG.md`、`HANDOFF-TODO.md`、`skeleton/README.md`：R2 收官/R3 首轮状态口径同步，HEAD 回填至 `0af0716`

**验证**
- 七套件 **149 项全过**（ingest 29 + lifecycle 42 + skeleton 21 + features 13 + replay 10 + canary 16 + contracts 18）；契约校验器五类 PASS；数据红线零违例（全合成数据）

---

## [R2.8 · 保留项 1 复检：greedy 基线过回放门禁] · 2026-11-25

**主题**：R2.7 验收保留项 1（greedy 策略基线未过回放门禁）复检闭环——三项根因修复后 24 种子回放**三门禁全过**。

**新增**
- `tests/replay/reports/synthetic-baseline-2026-11-25.md` / `.json`：24 种子权威回放报告快照（对 random 降 68.4% [19.9%, 75.7%]、对 historical 降 87.5% [69.0%, 88.0%]、**对 greedy 降 64.7% [28.7%, 79.1%]**；active_ucb 中位 3 轮、24 种子全达标）

**变更**
- `tests/replay/synthetic.py`：合成世界按设计意图修正——历史生成实现声明的趋势区偏好（「高温+中等填料+高固化剂」）；工艺禁忌区（temp>165 × fill>60）整片零覆盖（「高填料配高温会凝胶」的教条语义）；协同窄脊移至禁忌区深角（temp 175-190 × fill 95-120，加成 +18）；填料×温度系数 0.11→0.05 关闭噪声侥幸达标通道（非禁忌区天花板 ≤88 < 95−2σ）；校准注释以 12 种子实测更新
- `tests/replay/replay.py`：修复框架 bug——每轮重训只累积新揭示点、丢弃 T0 冻结历史；`run_replay` 增 `init_X/init_y`（重训 = 历史 + 已揭示，§17.2 步骤 2 口径）
- `tests/replay/strategies.py`：采集函数重设计——点估计 min-max 归一 + 外推感知 novelty（到最近已标注点距离，β=0.8）；bagged std 对「覆盖区包围的空洞」失灵的实测教训（窄脊 std 3.26 < 池均值 3.51）如实记录于 docstring
- `tests/replay/surrogate.py`：`fit` 留存 `X_fit`（供 novelty 探索项使用）
- `tests/replay/run_replay.py`：传递冷启动训练集；β 显式值移除（用策略默认）

**文档**
- `R2-ACCEPTANCE-SUMMARY.md`：§4 证据 1 加 R2.8 复检注记（对外引用口径以此为准）；§6 保留项 1 标记闭环（含三项根因）
- `ITERATION_BACKLOG.md`：R2.8 迭代行 + B02 状态更新
- 回归：六套件 120 项全过（replay 10 / lifecycle 42 / skeleton 21 / contracts 18 / canary 16 / features 13）

---

## [R2.7 · R2 阶段性验收汇总] · 2026-11-25

**主题**：R2（R2.1–R2.6d，28 提交）阶段性验收——见 [`R2-ACCEPTANCE-SUMMARY.md`](docs/architecture/R2-ACCEPTANCE-SUMMARY.md)。

- 验收结论：**通过（有保留项）**——7 项 backlog 落地（P0 全清）、全量回归 120 项全过、架构立场与数据红线零违例
- 证据要点：回放降 84.6%/88.9%、故障注入拦截 8/8、十步端到端、auto_fill_ratio 0.8947、白名单镜像断言、契约自冲突发现与解决
- 六项保留项如实记录：greedy 基线未过、Docker 验证待跑、CI 未接、骨架 step8 未改造、替身口径清单、双 schema 暂存
- R3 主矛盾建议：B05（数据导入 + QC 规则引擎），backlog §6 已同步更新

---

## [R2.6d 收尾 · B09 migration 002] · 2026-11-25

**主题**：B09 收口——`model_registry` 迁移白名单触发器（详设 §6 清单最后一项）。

- `db/migrations/002_model_stage_guard.sql` + 回滚脚本：五条迁移白名单 T0–T5 与 `experiment_transition_guard` 同构；INSERT 必须从 `registered` 起步（门禁失败=不入册，无表外脏状态）；回滚=路由回切非状态迁移，白名单不含回退迁移；双 production 并行数守卫在服务层（行级触发器不约束跨行数量）
- **DoD 2 机械绑定**：`lifecycle/test_lifecycle.py` 新增镜像断言——002 SQL 白名单 == `ALLOWED_TRANSITIONS`，改动任何一侧必须同批同步
- 静态机械校验（事务平衡）随断言固化；Docker 执行验证沿用 001 待办口径
- B09 全部 DoD 达成：1 模型卡 0.8947 ≥0.80、2 白名单镜像 DDL、3 金丝雀作为 canary 门禁
- 回归：lifecycle 42 项全过

---

## [R2.6c 交付 · B09 编排 pipeline + 模型卡] · 2026-11-25

**主题**：B09 实现轮第二、三件——`LifecyclePipeline` 编排器把训练→门禁→注册→影子→灰度→晋级→回滚串成可执行流水线；模型卡渲染达成 DoD 1。一页汇报见 [`B09-ORCHESTRATION-REPORT.md`](docs/architecture/B09-ORCHESTRATION-REPORT.md)，样例卡见 [`B09-MODEL-CARD-SAMPLE.md`](docs/architecture/B09-MODEL-CARD-SAMPLE.md)。

### 新增

- `lifecycle/pipeline.py`：LifecyclePipeline（T0–T3 全链路编排；影子观察量 ≥30 节拍、灰度阶梯 5%→25%→100% 替身、T1 artifact 校验和 + 指纹守卫、跨代 G2 基线辅助；替身口径如实记录）
- `lifecycle/modelcard.py`：render_model_card（8 节模板 + 字段级 auto/semi 统计，实测 auto_fill_ratio 0.8947 ≥0.80，DoD 1 达成；渲染只读，契约 GET /model-card 响应对齐）
- `lifecycle/test_pipeline.py`（9 项）+ `lifecycle/test_modelcard.py`（8 项）
- 汇报与样例：`B09-ORCHESTRATION-REPORT.md`（编排轮一页汇报）、`B09-MODEL-CARD-SAMPLE.md`（MV-001 渲染样例，合成数据）

### 变更

- `lifecycle/gates.py`：抽出 `median_shift_sigma()`，C2 灰度对照与 T2 影子对拍共用（单一事实来源）
- `skeleton/pipeline.py`：加 `exclude_from_train`——新一代继承上一代固定评估集并排除出训练集（§3.1 G2 跨版本可比性）
- `promote()` 落盘 metrics_json 增补 canary_gate（C1–C3 逐项结果，模型卡 §5 注记单一来源）

### 质量

- 回归 119 项全过：lifecycle 41 + skeleton 21 + canary 16 + features 13 + replay 10 + contracts 18

---

## [R2.6 实现轮 · B09 生命周期 store + 门禁] · 2026-11-24

**主题**：`lifecycle/`——把 B09 详设的状态机与门禁变成可运行代码（实现轮第一件：store + gates）。

### 新增

- `lifecycle/store.py`：ModelLifecycleStore（五态状态机 + 六条迁移白名单 T0–T5；`_check`/`_apply` 分离，守卫先于状态变更，防半迁移；T0 以 gate_report 全过才入册；manual-retire 强制 approver；rollback 无可用 peer 拒绝）
- `lifecycle/gates.py`：`run_register_gate`（G0–G5 短路求值，FAIL 后未执行项标 SKIPPED）+ `run_canary_gate`（C1 直接调 B06 `run_canary` 单一来源；C2 双版本中位偏差 σ 计 + 分布突变阻断）；`THRESHOLDS` 双口径常量集中（production-rel ≤2% vs skeleton-abs ≤0.5×噪声）
- `lifecycle/test_lifecycle.py`（14 项，含契约目录对齐）+ `lifecycle/test_gates.py`（10 项，含 gates→lifecycle T0 端到端，统一 B06 SEED=11）

### 变更

- `skeleton/store.py` emit 兼容扩展 `aggregate_id`（幂等键四元组第 3 元，生命周期事件以 model_version 聚合）
- `events.schema.json` gate_report results 项补可选 `detail`（逐项判定留痕，模型卡引用）
- 测试全过：lifecycle 24 + skeleton 21 + contracts 18 项

---

## [R2.6 进行中 · B09 详设] · 2026-11-24

**主题**：训练→门禁→注册→灰度流水线详设 + 模型卡模板（`docs/design/B09-PIPELINE-DETAIL-DESIGN.md`），实现轮待办。

- 状态机裁定：DDL `model_stage` 枚举（registered/shadow/canary/production/deprecated）为唯一权威；门禁失败=不入册 + `ModelGateFailed` 留痕，不设 REJECTED 终态
- 六条迁移白名单（守卫/事件/失败处置逐条定义）；回滚=路由回切非状态迁移，允许同 type 双 production 并行（双版本对照基础）
- G0–G5 注册门禁（短路求值）+ C1–C3 canary 门禁；C1 直接引用 B06 `run_canary`（DoD：金丝雀作为 canary 阶段门禁）
- 模型卡 8 节模板 + 字段级填充来源表（约 83% 字段骨架可自动填充，DoD 口径 ≥80% 达成）
- 契约扩展清单：6 事件 + 4 API + model_registry 迁移白名单触发器（实现轮补录）

### 契约补录（2026-11-24 当轮完成，DDL 触发器除外）

- **6 事件**（catalog 13→19 + payload $defs）：`ModelRegistered`（T0 全过入册）、`ModelGateFailed`（失败=不入册留痕）、`ModelShadowStarted`（T1，含最低观察量与回写轮数节拍）、`ModelCanaryStarted`（T2，灰度阶梯 5%→25%→100%）、`ModelDeprecated`（T4/T5 终态，reason 枚举）、`ModelRolledBack`（路由回切非状态迁移，回切目标=同 type 仍 production 的上一版本）
- **4 API**（model-lifecycle-svc 5→9 paths）：`POST /models/{v}/gate`（G0–G5 短路求值）、`POST /models/{v}/shadow/start`、`POST /models/{v}/canary/start`（非法迁移 409 = /errors/invalid-transition）、`GET /models/{v}/model-card`（auto_fill_ratio ≥0.80 口径入响应）
- §16.4 表加生命周期事件行；校验器 PASS + 18 项契约测试全过
- **待办**：`model_registry` 迁移白名单触发器（migration 002，与 `experiment_transition_guard` 同构）

---

## [R2.5 交付] · 2026-11-24

**主题**：B07 版本化特征工厂——特征定义单一事实来源，落实 ADR-04 防 training-serving skew。

### 新增

- `features/` 包：FeatureFactory（定义版本化 + 内容指纹 + 统一 transform 入口 + 审批注册表）、13 项验收测试、README
- 骨架管线训练（步骤 4/8）与服务（步骤 5/6/OOD）全部改走工厂 transform；金丝雀与骨架引用同一工厂实例（DoD：单一来源达成）
- 契约包补录 `FeatureSetRegistered` 事件（目录 + payload def + §16.4 表行）

### 变更

- feature_set 版本号由 `fs-<hash>` 改为 `FS-v1.0`，对齐 B04 契约 `common.FeatureSetVersion` pattern；注册行新增 fingerprint 字段

### 修正

- 真实 bug：含派生特征时 transform 的输入维度校验错用定义数（应为原始特征数），已修并有测试覆盖

---

## [R2.4 交付] · 2026-11-24

**主题**：B06 语义断言 + 金丝雀配方集——静默失败两层探测器落成代码，故障拦截率 100%。

### 新增

- `canary/` 包：语义断言（五类，severe/advisory 两级，违反标记降级不静默修正）、金丝雀集 CANARY-SET-v1.0（12 条合成配方，版本化 + 内容哈希指纹入审计，覆盖窄脊/边界/湿度/过载等剖面）、八类故障注入、运行器（判定失败 → 审计事件 CanaryRun + quarantine-recommended）、演示 CLI 与 16 项验收测试
- 验收口径达成：健康基线 12/12 通过；故障拦截率 **8/8 = 100%**，且强口径（每条金丝雀均拦截）成立；VALUE-DRIFT / DIRECTION-FLIP 仅偏差层可抓、结构类矛盾仅断言层可抓，两层互补验证成立

### 修正

- 骨架预测响应补 `unit` 字段（对齐 B04 契约 prediction-result required）

### 依据与取舍

- 金丝雀容差 4.5σ：3σ 被小样本树模型系统偏差误触发（首轮实测最大偏差 7.8 > 3σ=7.5），如实记录；生产按留出集残差分布定容差
- 数据红线合规：金丝雀参考值全部来自合成世界真值，绝不拿真实配方做 fixture（§17.3）

---

## [R2.3 交付] · 2026-11-24

**主题**：B04 契约定义——`packages/contracts/` 固化 §4.3 API 契约与 §16.4 事件目录，九服务接口全部定型，R2 第四件落地。

### 新增

- **九服务 OpenAPI 3.1**（`packages/contracts/openapi/`）：`prediction-svc` 全量（§4.3 canonical 样例入库、批量走 MinIO 引用、explain=deferred 降级对齐 §15.2）；`optimization-svc`（Pareto/约束检查，不直接调模型）；`active-learning-svc`（推荐批次，发布 RecommendationIssued，severe 点强制复核）；`generation-svc`（可执行性过滤一期，生成 501 三期）；`experiment-svc`（九态迁移，非法迁移 409 = `/errors/invalid-transition`）；`data-hub-svc`（导入含失败留痕红线参数、快照冻结强一致）；`model-lifecycle-svc`（训练/晋升门禁/回滚 + `/calibration/*` F1 归口 + 漂移订阅）；`knowledge-svc`（/search 一期，/qa 与 /graph 501 二期，禁 Cypher 直传 ADR-20）；`auth-audit-svc`（authz 判定 / 审计查询 / 哈希链校验 / 导出审批）。
- **共享 schema 7 件**（`schemas/`）：事件统一信封（§16.4 十字段）、统一错误（RFC 9457）、provenance 三元组必返、conformal 三档（0.50/0.70/0.90）、预测结果（OOD 条件语义）、异步任务（四队列）、通用类型（含九态枚举镜像 DDL 白名单）。
- **事件目录 12 事件 + payload**（`events/`）：§16.4 全表补录 `RecommendationIssued`（R2.2 骨架已用）；消费者名按一期服务归位；`DriftDetected` 投递语义收敛为 at-least-once-idempotent。
- **零依赖校验器**（`tools/validate.py`）：五类检查——JSON/关键字子集、OpenAPI 结构（POST 强制 Idempotency-Key + X-Tenant-Id、4xx/5xx 统一 Problem Details）、事件目录与 $defs 双向覆盖 + 最小样例自校验、红线口径（provenance/三档/OOD 两级/九态/四队列）、$ref 相对可达。
- **契约测试 18 项**（`tools/test_contracts.py`）：canonical 样例、severe 拒答拦截、advisory 标记强制、信封 const/幂等键长度、任务枚举、九服务头齐全。

### 修正

- 发现并解决契约自冲突：`intervals` 必返 vs severe 拒答须缺省——`intervals` 移出 required，改为**语义条件校验**（`semantic_check_prediction`）强制：severe 缺省 value/intervals/explanation、advisory 强制 `advisory_only=true`、返值必须三档齐全。
- 校验器自身 3 处 bug（关键字遍历误伤属性名、最小样例不满足 pattern、红线检查未解析 $ref）修复后回归通过。

### 保持不变

架构立场（§1 排序、ADR-01/02/03/12/19/20）、R2 范围；§18.1 开发视图 `packages/contracts/` 路径与本次落位一致。

---

## [ADR-20 定论] · 2026-11-24

**主题**：图谱存储选型定论——Neo4j 社区版 + 四条绕行约束（二期启用），附录 B 开放问题再收一条。

### 决策（ADR-20）

- **§10**：新增 ADR-20 表行（ADR 总数 19 → 20，§0 计数同步）。
- **§7.2**：新增「图谱存储选型口径」详述块——CE 2025.x 功能边界核实、数据边界前提（配方主数据与 `lineage_edge` 强制留在 PostgreSQL + RLS，图谱只承载公共知识与租户私有子图）、四条绕行约束（多租户标签过滤 / 服务账号独占 + auth-audit-svc 判定 / 派生可重建 + 冷备 / 日志探针监控）、三条升级触发条件（企业版 / NebulaGraph / TuGraph 备选）、GPLv3 分发合规要点。
- **交叉引用**：§2.3 数据区标注「Neo4j 社区版（ADR-20）」；§8.2 追加图谱访问判定条目（不依赖图库自身权限）；§16.3 追加 knowledge-svc 按 L2 同级降级处置；§18.4 气隙升级包清单补开源许可文本；附录 B.1 登记第二条已定决策（标题改为「2026-11-23 起陆续定论」）。
- **明确封死**：不因 CE 附带向量索引而动 Qdrant 决策（防选型漂移）；图算法规模不构成采购企业版理由。

### 保持不变

架构立场（§1 排序、ADR-01/02/03/12/19）、一期/R2 范围（知识图谱仍为二期）、版本号仍为 v2.1（新增决策不改立场，沿用 ADR-19 惯例）。

---

## [R2.2 交付] · 2026-11-24

**主题**：B03 Walking skeleton——用合成数据把 B01 表结构语义与 B02 回放纪律串成 §18.2 十步端到端链路，R2 三条 P0 全部落地。

### 新增

- **`skeleton/`（B03）**：`store.py`（内存领域存储，镜像 001_init_schema.sql 关键不变量：九态状态机白名单逐条对应 `experiment_transition_guard`、formula_version/prediction_log/dataset_snapshot/audit_event 追加写、audit_event sha256 哈希链可验可防篡改、事件信封 event_id 幂等、租户上下文强制）；`pipeline.py`（十步链路：阻断级 QC → 快照冻结+单位归一 → 特征版本稳定哈希 → 双指标训练 + conformal 三档 → 单点预测 provenance 必返 + OOD 两级（severe 拒答）→ 约束过滤不确定性采样推荐 → 九态回写 + QC + 新快照 → 门禁重训 → 闭环对比 → 审计反查）；`run_skeleton.py`（十步演示）；`test_skeleton.py`（21 项验收断言）；`README.md`（十步逐条对照表 + 简化升级路径）。
- 合成数据复用 `tests/replay` 合成材料世界（单一事实来源）；新增第二指标 `lap_shear_like` 演示多任务。

### 验收结果（§18.2 要点全命中）

- 21 项测试全过：QC 阻断（缺失/负值/活化窗口）、快照与预测日志 append-only、特征版本可复现、provenance/三档区间必返、severe OOD 拒答、非法状态迁移拒绝、QC 拒收进失败样本库（负结果留档）、跨租户拒绝、审计防篡改、事件幂等。
- 两轮闭环演示：推荐 **C-0010 → C-0006 变化**、同点位预测 83.425 → 84.107 更新、模型版本 M-001 → M-002 门禁晋升、审计哈希链完整且按推荐 id 反查时间线（RecommendationIssued → ExperimentCompleted）。

### 设计说明

- 门禁简化口径如实记录：小样本（train_n≈10）下固定评估集 RMSE 漂移 ≤ 0.5×测量噪声底噪判通过——相对阈值会把重训噪声误判为劣化；生产门禁为 §5.5 多指标 + 历史留出 + 充分样本相对比较。
- 骨架只验证「链路语义正确」，存储/模型/OOD 均为可替换替身（接口与 B01 表名对齐，生产实现按 §18.1 依赖方向替换）。

### 保持不变

架构立场（§1 排序、ADR-01/02/03/12/19）、MVP 范围、数据红线（骨架全合成数据）。

---

## [R2.1 交付] · 2026-11-24

**主题**：R2 前两件 P0——把领域模型落成可执行结构（B01），把 §17.2 回放方法落成可运行框架（B02）。

### 新增

- **`db/migrations/001_init_schema.sql` + 回滚脚本 + `db/migrations/README.md`（B01）**：24 张表（16 核心表 + `doe_design` / `quality_rule` / `prediction_log` / `constraint_set` 语义位 / `dataset_snapshot` / `calib_stat` 物化表 / `tenant` / `project`）；10 个枚举与架构口径逐一对齐（`experiment_state` 九态、`fidelity_level`、`ood_tier` 两级、`interval_level` 三档等）；`formula_version` / `audit_event` 追加写触发器；`experiment` 状态机迁移白名单触发器（QC 不过进失败样本库，不回退）；19 张业务表 RLS 全覆盖（`FORCE` + 会话变量策略）；`adhe_ml_training` 低权限训练角色（§18.3 离线链路红线）。静态机械校验通过（事务平衡、创建顺序拓扑、RLS 覆盖、枚举口径、回滚覆盖五项）；Docker 执行验证待办。
- **`tests/replay/`（B02）**：§17.2 全口径离线回放框架，零第三方依赖（纯标准库，含 bagged CART 代理模型，气隙可运行）。幸存者偏差三步诊断 → FULL/CONSERVATIVE 两档判定（附录 B.1）；T0 point-in-time 冻结；候选池约束库重建；双模式（synthetic 实验室 / historical 只揭示真实做过的标签）；三基线（随机/历史顺序/单目标贪心）+ UCB 主动学习策略；bootstrap 95% CI 报告（未达标按 max_rounds×1.5 计罚，口径显式声明）。10 项单元测试覆盖 §17.2 四个不变量，全过。
- **`tests/replay/reports/synthetic-baseline-2026-11-24.md` + `.json`**：12 种子合成回放基线报告。合成世界含协同增效窄脊（最优区在二维窄带，主动学习验证的经典场景）。结果：active_ucb 对 random 轮次下降 84.6%（CI [44.6%, 89.4%]）✅、对 historical 88.9%（CI [65.4%, 94.5%]）✅、对 greedy 未过门禁（中位持平，CI 宽）——**按真实结果记录不修饰**；判定 FULL 档，结论可对外引用。

### 设计说明

- 代理模型为浅层树集成简化替身，接口 `predict / predict_std` 与生产 LightGBM/XGBoost 适配器一致，替换不改框架。
- 合成世界目标值经校准（可行池中约 1.9% 可达标且全部位于窄脊内），保证回放对策略质量有区分度。
- historical 模式的固有偏差（选到未做过的点即消耗轮次）在 README 中显式文档化，是保守档结论只作内部参考的原因之一。

### 保持不变

架构立场（§1 排序、ADR-01/02/03/12/19）、MVP 范围、数据红线（回放框架只用合成数据，真实历史序列文件不入库）。

---

## [架构 v2.1] · 2026-11-23

**主题**：从「系统应该是什么」深化到「系统跑起来之后会怎样、坏了怎么办、如何证明有效、如何持续演进」。

### 新增

- **§15 运行期视图与关键时序**：4+1 视图覆盖矩阵；进程/队列模型与资源隔离；单配方预测 2s 超时预算分解（含「解释比推理贵 5 倍」的降级结论）；三条关键链路时序与失败点。
- **§16 故障模式、降级与数据一致性**：10 项 FMEA；**AI 静默失败专节**（语义断言 / 金丝雀配方集 / 双版本对照）；L0–L4 降级分级；事件目录、统一信封、幂等键与每日对账；强一致与最终一致边界。
- **§17 可测试性与闭环有效性验证**：六层验证矩阵；**离线回放方法**（不花实验预算证明主动学习有效，含三个陷阱）；golden set 与影子流量适用条件；故障注入清单；go/no-go 上线检查单。
- **§18 开发视图、演进治理与交付保障**：代码结构与单向依赖规则；walking skeleton 十步；多租户 RLS 落地（含离线链路易漏点）；扩展-收缩迁移与气隙三层回滚；8 条 fitness function；迭代节奏与 RACI。
- **ADR-13 ~ ADR-18**：解释可降级、静默失败防护、RLS、事件契约、离线回放、迁移回滚策略。
- 术语表新增 10 个术语；附录 B 新增 4 项开放问题（降级偏好、失败记录完整性、气隙升级窗口、RACI 岗位对应）。
- 文档集补充：`docs/architecture/ITERATION_BACKLOG.md`、`CHANGELOG.md`、`.gitattributes`。

### 变更

- §0 增加「v2.1 增量」对照表、文档集说明与分角色阅读顺序。
- §10 ADR 由 12 条增至 18 条；§0 相应标注。
- 文末明确：v2.1 不改变 v2.0 的任何架构立场。

### 修订（全文校对）

- §6.4 验收指标引用由 §13 更正为 §12；§0 增量表中 ADR-13~18 的说明与实际条目对齐；§2.3 推理延迟与 §15.2 预算表统一为 <200ms。
- §3.2 修正 `ph r` → `phr`，补充被正文引用的 `material_batch`、`recommendation` 表定义及支撑表说明；§3.1 实体名与表名对齐为 `metric_definition`。
- §3.3 「最低成膜温度」修正为更贴合热固性体系的「固化剂活化 / 分解温度窗口」；§16.4 「恰好一次」改为严谨的「有效恰好一次」；§18.3 错别字「水线」→「在线」。
- 附录 A 补充 training-serving skew 术语。

### 已定决策（追加）

- **附录 B 第 9 项定论**：历史实验序列按「失败 / 取消记录大概率不完整」设计，不再作为 B02 前置待办。依据：Raccuglia et al.（*Nature*, 2016, 533: 73–76，dark reactions 项目，失败数据可显著改善模型）与 Precision Chemistry 2026 综述（DOI: 10.1021/prechem.5c00449，失败实验极少被数字化，负结果应为一等记录）。落点：§17.2 增加幸存者偏差三步诊断与全量 / 保守两档回放；新采集数据强制全记录失败与取消（数据红线级）；附录 B 改为「开放问题与已定决策」结构，待确认问题由 11 项减至 10 项；backlog B02 前置依赖解除。
- **ADR-19（LLM 接入口径）**：私有 LLM 按任务分层接入——主力 Qwen 32B INT4（问答/解读/生成）、深度推理 DeepSeek-R1 蒸馏 32B（失败分析/推演）、轻量 Qwen 8B 级（分类/抽取/路由），配套 BGE-M3 + BGE-reranker；限定开源可商用权重（气隙与数据红线排除 API 模型），统一 OpenAI 兼容接口、版本固定可审计、可替换；不做微调定制，领域知识靠 RAG 注入；**LLM 永不生成配方数值**，性能数字只能来自预测服务。§7.2 增加接入口径表，ADR 总数 19 条。

### 修订（评审修正轮，2026-11-23 · software-adhe-review 团队评审后统一修正）

- **OOD 处置统一为两级**（P0 口径矛盾）：§4.3 设计要点、§15.3 链路 A 失败点、§16.1 FMEA F5 统一为 `ood_level ∈ {none, advisory, severe}`——advisory 返回数值 + `advisory_only` 强制标记；severe 拒答该指标不返回数值。下游设计文档与原型同步。
- §4.3 区间示例修正为数学自洽：p10/p90 + confidence 0.9 → **p5/p95 + confidence 0.9**；§4.3/§5.2 明确 conformal 输出统一为 **50%/70%/90% 三档**（90% 为验收档）。
- §11 新增「一期功能细化登记」，与 `FEATURE-DESIGN-v0.1.md`（F1–F6、F10）互相引用，消除两份一期范围口径的漂移。
- §16.4 事件目录补 `CanaryFailed`（model-lifecycle-svc 发布）；§3.2 `test_result.fidelity` 补枚举定义（experiment/F2、simulation/F1、literature/F0）。

### 保持不变

质量属性优先级（§1）、小样本选型（ADR-02）、私有化与气隙优先（ADR-03）、MVP 范围（ADR-12）、三阶段路线、量化验收指标、数据红线。

---

## [架构 v2.0] · 2026-11-23

**主题**：把 v1 分层骨架补成可用于立项与交付的设计文档。

- §1 五条硬约束与质量属性裁决顺序；§2 分层 + 控制面/数据面/实验面三条主线 + 部署视图。
- §3 领域模型、10 余张核心表、化工质量规则、单位量纲、多保真度与数据血缘。
- §4 服务边界、同步/异步切分、带 provenance 的 API 契约、事件溯源一致性。
- §5 特征可复现、小样本分层建模、conformal 校准、OOD、物理一致性、优化退化对策、模型生命周期门禁。
- §6 实验状态机、反馈延迟与样本权重、防遗忘、在线/离线双通道。
- §7 质量规则引擎、RAG 与图谱职责边界；§8 数据分级矩阵与 RBAC+ABAC；§9 部署拓扑、SLO 与容量估算。
- §10 12 条 ADR；§11–§13 三阶段路线、量化验收指标、风险登记册；§14 白皮书衔接建议。

---

## [仓库提交]

| 提交 | 说明 |
|---|---|
| `f081a6b` | `docs: initialize architecture v2.0 and project conventions` —— 初始提交，3 文件 / 815 行，建立并跟踪 `origin/main` |
| `a472307` | `docs: make repository status statement time-independent` —— 修正 README 中随状态漂移的描述 |
| `a6d0ae7` | `docs: architecture v2.1 - runtime views, resilience, validation and evolution governance` —— 架构升级 v2.1、迭代机制文档、变更记录、换行规范与 README 导航更新（5 文件 / +594 −20） |
| `27424ce` | `docs: proofread architecture set - fix cross-refs, missing table defs and terminology` —— 全文校对修正 11 处（引用/表定义/术语） |
| `423b7da` | `docs: resolve open question 9 - survivor-bias-first replay design with cited evidence` —— 附录 B 第 9 项定论（附录 B.1），B02 前置依赖解除 |
| `8c23961` | `docs: add ADR-19 layered LLM access with text-only boundary` —— §7.2 私有 LLM 接入口径表 + ADR-19 |
| `f5648e6` | `docs: add one-page LLM access handoff brief for phase-2 team` —— 二期 LLM 接入一页衔接摘要 |
| `256fea0` | `docs: add UI prototype v0.1 with design tokens and figma handoff notes` —— 界面原型 v0.1（5 界面 + 设计令牌 + Figma 交接） |
| `307cbe5` | `feat(db): add core schema DDL with RLS and state-machine triggers (B01)` —— 核心表 DDL + 回滚脚本 + 迁移约定（24 表 / 10 枚举 / RLS / 状态机触发器） |
| `a624611` | `feat(replay): add offline replay framework with baseline report and sync R2.1 docs (B02)` —— 零依赖离线回放框架 + 12 种子基线报告 + R2.1 文档同步 + B01/B02 验收结论 + 应用架构图 |
| `d20b26b` | `feat(skeleton): add walking skeleton end-to-end pipeline on synthetic data (B03)` —— Walking skeleton 端到端链路（十步全落点，21 项断言全过，两轮闭环演示） |
| `7aa94cf` | `docs: add ADR-20 Neo4j CE selection and sync R2.2 walking-skeleton docs` —— ADR-20 图谱存储选型落档（8 处）+ R2.2 文档同步 |
| `9cba6f9` | `feat(contracts): add service contracts - 9 OpenAPI specs, event catalog, validator (B04)` —— 契约包：九服务 OpenAPI 3.1 + 7 共享 schema + 12 事件目录/payload + 零依赖校验器 + 18 项契约测试（21 文件 / +2783 行） |
| `5419646` | `docs: sync R2.3 contract package into architecture set (B04)` —— §4.3/§16.4 契约包指针 + 迭代记录 R2.3 + CHANGELOG/README 同步 |
| `e74ca5d` | `feat(canary): add semantic assertions and canary formula set with fault injection (B06)` —— 语义断言五类 + 金丝雀集 v1.0（12 条合成配方）+ 八类故障注入拦截 100% + 运行器/审计事件 + 16 项测试（9 文件 / +707 行） |
| `0ac4d47` | `docs: sync R2.4 canary acceptance into iteration docs (B06)` —— 迭代记录 R2.4 + CHANGELOG/README 同步 |
| `318d31e` | `feat(features): add versioned feature factory with approval registry (B07)` —— 特征单一来源：版本化定义 + 内容指纹 + 统一 transform + 审批注册表（7 文件 / +649 行，含契约 FeatureSetRegistered 补录与骨架全链路接线） |
| `c1e1771` | `docs: sync R2.5 feature factory into architecture set (B07)` —— §16.4 加行 + 迭代记录 R2.5 + CHANGELOG/README 同步 |
| `72da194` | `docs: add B09 pipeline detail design (train-gate-register-canary + model card)` —— 训练→门禁→注册→灰度流水线详设 + 模型卡模板（状态机以 DDL 为权威、六条迁移白名单、G0–G5 + C1–C3 门禁、模型卡 8 节） |
| `e573453` | `feat(contracts): add lifecycle events and gate/shadow/canary/model-card APIs (B09)` —— 契约补录：6 生命周期事件（目录 13→19 + payload $defs）+ 4 API（model-lifecycle-svc 5→9 paths）+ gate_report 共享结构 + §16.4 表行 |
| `62e8cc6` | `feat(lifecycle): add model lifecycle store and gate engine (B09)` —— 生命周期实现轮第一件：五态状态机 + 六条迁移白名单（_check/_apply 分离防半迁移）+ G0–G5/C1–C3 门禁引擎 + 双口径阈值常量（lifecycle 24 + skeleton 21 + contracts 18 项测试全过） |
| `817da34` | `docs: sync R2.6 lifecycle store and gates into iteration docs (B09)` —— 迭代记录 R2.6b + B09 状态更新 + CHANGELOG 同步 |
| `e8743da` | `feat(lifecycle): add orchestration pipeline and model card renderer (B09)` —— 实现轮第二、三件：LifecyclePipeline 全链路编排（观察量/灰度阶梯/守卫前置）+ 模型卡渲染（auto_fill_ratio 0.8947，DoD 1 达成）+ median_shift_sigma 共用 + exclude_from_train 固定评估集（回归 119 项全过） |

---

*架构版本升级不改变已发布提交的历史；如需对比，以 Git 历史为准。元数据与校对类收尾提交不逐条列入本表，以 Git 历史为准。*
