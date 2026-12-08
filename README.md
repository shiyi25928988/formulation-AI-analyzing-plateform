# Formulation AI Platform · AdheFormAI

面向胶粘剂 / 电子封装材料配方研发的智能设计平台。

**核心立场**：不做一次性的黑盒性能预测，而是交付一套「**预测 → 推荐 → 实验 → 反馈**」的持续收敛闭环——用更少的实验轮次找到满足多目标约束的配方，并保证每一次输出都可解释、可追溯、可审计。

---

## 当前状态

> **R2 已收官**：核心表 DDL、离线回放框架、walking skeleton（三条 P0）、服务契约包（B04）、语义断言 + 金丝雀配方集（B06）、版本化特征工厂（B07）、训练 → 门禁 → 注册 → 灰度流水线与模型卡（B09）均已落地；验收见 [`docs/architecture/R2-ACCEPTANCE-SUMMARY.md`](docs/architecture/R2-ACCEPTANCE-SUMMARY.md)（通过，保留项如实记录）。R3 已落地 B05 数据导入 + QC 阻断级规则引擎，收口 R2 保留项 4/6（骨架正式门禁 + `model_registry` 单 schema），收口保留项 2/3（迁移实机执行验证 + CI 接入），并在 R3.3 / R3.4 / R3.5 交付 **data-hub-svc、experiment-svc、prediction-svc 三个可运行实现**（真 PostgreSQL + HTTP + 运行时契约门禁；prediction 为首个无状态推理服务），R3.6 落地 **`lineage_edge` 血缘写入与双向查询**（§7.3：事件推导 + 冻结补录 + 溯源完整率审计，验收硬指标「溯源完整率 100%」从零代码变为可测），R3.7 落地 **optimization-svc**（多目标 Pareto + 约束检查，推理一律经 prediction-svc 注入端口——边界原则机械化）。

| 项目 | 状态 |
|---|---|
| 架构设计（v2.1） | 已完成，见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)；§15–§18 补齐运行期视图、故障韧性、有效性验证与演进治理 |
| 迭代机制 | 已建立，见 [`docs/architecture/ITERATION_BACKLOG.md`](docs/architecture/ITERATION_BACKLOG.md) |
| 领域模型 / DDL | **已落地**：`db/migrations/` 001–004（001 的 24 表 / 10 枚举 / RLS / 状态机触发器；003 补 `domain_event` 事件信封与哈希链、`quality_rule` 的 `expression`/`scope`、`qc_reject`/`qc_review_queue`；004 补 `experiment_state_log` 追加写状态日志与 `experiment.priority` 列）；断言组 A–L 共 64 条 × 2 轮执行验证全过，`bash db/migrations/verify/run_verify.sh` |
| 离线回放框架 | **已落地**：`tests/replay/`（零依赖纯标准库；幸存者偏差诊断 + 三基线 + bootstrap CI；12 种子合成回放基线报告已产出） |
| 服务与 API 契约 | 九服务 OpenAPI 3.1 + 事件信封/payload JSON Schema + 零依赖校验器与 18 项契约测试（`packages/contracts/`，B04） |
| Walking skeleton | **已打通**：`skeleton/`（§18.2 十步端到端 + 25 项断言全过；两轮闭环演示推荐变化与审计反查命中；R3.1 起 step4/step8 走 lifecycle 正式门禁 G0–G5 与统一 `model_registry` schema；见 [`skeleton/README.md`](skeleton/README.md)） |
| 静默失败防线 | **已落地**：`canary/`（语义断言五类 + 金丝雀集 v1.0 十二条合成配方；八类故障注入拦截率 100%；见 [`canary/README.md`](canary/README.md)） |
| 特征单一来源 | **已落地**：`features/`（版本化特征工厂，训练与服务共用 transform，指纹入审计，变更走审批；见 [`features/README.md`](features/README.md)） |
| 数据导入 / QC | **R3 首轮落地**：`ingest/`（声明式规则集 + 三路处置 + 失败样本库，规则版本随快照冻结；29 项测试全过；骨架步骤 1 已接正式引擎；见 [`ingest/README.md`](ingest/README.md)） |
| 可运行服务 | **已落地三个**：`datahub/`（R3.3，data-hub-svc：真 PostgreSQL 存储适配 + 标准库 HTTP + 运行时契约门禁；57 项测试；见 [`datahub/README.md`](datahub/README.md)）；`experiment/`（R3.4，experiment-svc：九态状态机 + 状态日志 + 结果回写，白名单镜像 001 DDL 机械绑定；41 项测试；见 [`experiment/README.md`](experiment/README.md)）；`prediction/`（R3.5，prediction-svc：首个无状态推理服务——provenance 三元组必返、severe OOD 拒答、三档区间未校准显式标记；44 项测试；见 [`prediction/README.md`](prediction/README.md)）。R3.6 补齐 §7.3 血缘：`datahub/lineage.py` 事件推导写边 + 双向 BFS + 溯源完整率审计（40 项测试，并入 datahub 套件 97 项）。R3.7 落地 `optimization/`（optimization-svc：Pareto 非支配排序 + 约束检查 + 异步任务态，severe OOD 整点剔除、skew 即任务 failed、预算严格计数；36 项测试；见 [`optimization/README.md`](optimization/README.md)）。R3.8 落地 `active_learning/`（active-learning-svc：UCB/EI 采集 + DOE 冷启动 + 批次去冗余 + `RecommendationIssued` 运行时契约门禁；severe OOD 披露而非剔除——契约语义与 prediction/optimization 相反）。R3.9 补齐其 **HTTP 层与事件总线**（`domain_event` 落库 + 血缘自动成边）。R3.10 **surrogate / pool_reader 接真**：migration 005 `model_artifact`（append-only 工件存储 + checksum 复算）、`RegistrySurrogate`（真 DDL 口径 + stage 守卫）、`DbPoolReader`（`doe:` 候选池）、`assemble_service` 真库装配；53 项测试，见 [`active_learning/README.md`](active_learning/README.md)）。R3.11 **训练侧落工件**：skeleton/lifecycle T0 注册即 `save_artifact` 落 model_artifact（门禁失败不落工件）、注册行真 DDL 列口径（version/stage/artifact_ref…，保留项 5 列口径收口）、T1 守卫升级 `load_artifact` checksum 复算、训练实现换 TreeEnsemble 生产 surrogate——「训练落工件 → RegistrySurrogate 加载」工件链路贯通。**B08 前端启动（R3.12）**：`web/`（配方工作台 / Pareto 图 / 实验台 + 数据面，vanilla JS 零依赖 + 标准库反代；demo 装配器一个进程拉起五条真实链路；§16.3 降级提示全落地；见 [`web/README.md`](web/README.md)）。R3.13 **真库写侧接线**：migration 006 `recommendation.batch_code`（契约批次标识第四次补列）+ 批次落表端口（先持久化后广播）+ experiment 按 code 解析采纳并回写 accepted；快照/特征集行主键 uuid 化、注册行 FK 解析真实 uuid（事件/provenance 保持契约 pattern code——口径分流）；DemoStore 登记表强制 pg 写侧校验。R3.14 **T0 约束库写入端**：`datahub/constraint_pool.py`（约束重建生成器 + 生产写入端口 + 公式反变换），候选池按 code 幂等落 `doe_design.params_json`，demo 不再代写，读侧 `DbPoolReader` 端到端可消费。其余四服务仍只有契约 |
| CI / 部署清单 | **已接入**：[`.github/workflows/ci.yml`](.github/workflows/ci.yml) 三 job（十三套件 471 项 + 契约校验 / PG 16 迁移执行验证 A–P 断言 / 数据红线扫描）；B13 剩余 import-linter 与 OpenAPI diff 待建 |

---

## 文档导航

| 文档 | 内容 |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 架构总纲 v2.1。§1–§14：约束与质量属性、分层与三条主线、领域模型、服务契约、AI 工程化、闭环状态机、安全矩阵、部署与 SLO、20 条 ADR、路线与验收；§15–§18：运行期视图与时序、FMEA 与静默失败、离线回放验证、开发视图与演进治理 |
| [`docs/architecture/ITERATION_BACKLOG.md`](docs/architecture/ITERATION_BACKLOG.md) | 迭代原则、完成定义、按优先级排序的 14 项待办、迭代记录与下一轮目标 |
| [`docs/architecture/LLM-ACCESS-HANDOFF.md`](docs/architecture/LLM-ACCESS-HANDOFF.md) | 一页摘要：私有 LLM 接入从 ADR-12 到 ADR-19 的衔接口径（触发条件、预埋契约、选型档位、红线、二期待办） |
| [`docs/design/prototype-v0.1.html`](docs/design/prototype-v0.1.html) | 界面原型 v0.1（一期 MVP 范围）：5 个界面 + 设计令牌 + Figma 交接标注；二期屏灰显对应 ADR-12 范围冻结 |
| [`docs/design/FEATURE-DESIGN-v0.1.md`](docs/design/FEATURE-DESIGN-v0.1.md) | 功能点设计 v0.1（已评审）：架构能力承接清单，7 项一期功能（校准追踪 / 版本对比 / 批量筛选 / 质量看板 / 审批工作台 / 通知中心 / 批次推荐与 Pareto 简化视图）+ 3 项二期候选池登记 |
| [`docs/design/F01-F02-DETAIL-DESIGN.md`](docs/design/F01-F02-DETAIL-DESIGN.md) | F1 校准追踪 + F2 版本对比的工程详设（已评审）：计算口径、API 契约、数据与物化方案、组件与状态、边界与验收 |
| [`tests/replay/README.md`](tests/replay/README.md) | 离线回放框架使用说明：§17.2 全口径实现、两种回放模式、判读规则与升级路径 |
| [`skeleton/README.md`](skeleton/README.md) | Walking skeleton（B03）：§18.2 十步端到端链路逐条对照、镜像不变量清单与简化升级路径 |
| [`datahub/README.md`](datahub/README.md) | data-hub-svc 可运行实现（R3.3）：接真库暴露的五类问题、模块职责、RLS 与契约立场、替身清单 |
| [`experiment/README.md`](experiment/README.md) | experiment-svc 可运行实现（R3.4）：九态白名单镜像绑定、004 揭示的缺口（state_log / priority / 保留字）、COMPLETED 结果回写约定与替身清单 |
| §7.3 血缘（`datahub/lineage.py`，R3.6） | 事件推导规则表、边方向约定（下游→上游）、`record_snapshot_sources` 冻结补录、`audit()` 溯源完整率——见 [`datahub/README.md`](datahub/README.md) 血缘一节 |
| [`optimization/README.md`](optimization/README.md) | optimization-svc 可运行实现（R3.7）：推理经 prediction-svc 的端口注入、severe OOD / skew / 混 provenance 三类整点剔除、约束检查复用 QC 引擎口径与替身清单 |
| [`active_learning/README.md`](active_learning/README.md) | active-learning-svc 可运行实现（R3.8 服务层 + R3.9 HTTP/事件总线 + R3.10 surrogate/pool 接真 + R3.11 训练侧工件链路贯通）：§17.2 已验证采集口径、severe OOD 披露语义、`model_artifact` 工件加载与 `doe:` 候选池、四端口注入与替身清单 |
| [`prediction/README.md`](prediction/README.md) | prediction-svc 可运行实现（R3.5）：契约红线逐条机械化落实表、FormulaSpec 特征化映射、校准降级口径与替身清单 |
| [`packages/contracts/README.md`](packages/contracts/README.md) | 服务契约包（B04）：九服务 OpenAPI 3.1 + 事件目录/信封 schema + 校验器五类检查与红线口径速查 |
| [`canary/README.md`](canary/README.md) | 语义断言 + 金丝雀配方集（B06）：断言类别与静默失败来源对照、金丝雀覆盖剖面、八类故障注入拦截证据与生产集成路径 |
| [`features/README.md`](features/README.md) | 版本化特征工厂（B07）：口径表（版本/指纹/变换/审批）、13 项验收测试覆盖与生产集成路径 |
| [`ingest/README.md`](ingest/README.md) | 数据导入 + QC 规则引擎（B05）：三路处置、失败样本库、规则版本冻结、29 项验收测试与生产替换路径 |
| [`docs/design/B09-PIPELINE-DETAIL-DESIGN.md`](docs/design/B09-PIPELINE-DETAIL-DESIGN.md) | 训练→门禁→注册→灰度流水线详设（B09）：状态机白名单、G0–G5/C1–C3 门禁序列、模型卡模板与 ≥80% 自动填充来源表 |
| [`docs/architecture/B04-CHANGE-NOTES.md`](docs/architecture/B04-CHANGE-NOTES.md) | R2.3 变更说明：契约包交付清单、10 条关键契约决策、目录补录澄清、契约自冲突修正与验收结果 |
| [`CHANGELOG.md`](CHANGELOG.md) | 架构版本与仓库提交的变更对照 |

架构文档附录 B 现含 **2 项已定决策与 10 项待客户确认的开放问题**。已定决策一：「历史是否保留失败与取消记录」依据行业证据（失败实验极少被数字化，Raccuglia et al., *Nature* 2016）按「历史库大概率不完整」处理——离线回放内置幸存者偏差诊断，新采集数据强制全记录失败与取消。已定决策二：「图谱存储选型」定论 Neo4j 社区版 + 四条绕行约束（ADR-20），配方主数据与血缘强制留在 PostgreSQL + RLS。开放问题中「历史数据可用样本量」仍决定模型选型是否调整。

---

## 架构速览

```
L1 用户交互层     配方工作台 · 逆向设计台 · 实验管理 · 知识中心 · 系统管理
L2 应用服务层     预测 · 优化 · 主动学习 · 生成 · 项目/权限/审计（编排网关）
L3 AI 核心引擎    特征工厂 · 多任务预测 · 不确定性 · 优化/AL · 生成 · 生命周期
L3' 数据中台      配方/性能库 · 原材料库 · 文献/专利 · 版本血缘 · 质量校验
L4 基础设施       计算/GPU · 对象存储 · 模型仓库 · LIMS/ELN · 监控告警
```

分层之外，还有三条贯穿主线用于架构走查：**控制面**（版本/权限/灰度/审计）、**数据面**（特征/预测/结果/血缘）、**实验面**（推荐/执行/回写/重训）。任何新增需求都应能回答「落在哪个面、跨了几个面、跨面一致性如何保证」。

### 五条硬约束

1. 样本稀缺且昂贵（10²–10³ 量级，且偏向成功配方）
2. 配方即核心资产，强合规、私有化优先、可气隙交付
3. 决策需要可信理由，可解释性与不确定性与预测值同级
4. 性能目标互相冲突，输出 Pareto 前沿而非单一最优
5. 数据异构且脏，接入层需 schema 映射、单位归一与质量规则引擎

**质量属性裁决顺序**：数据安全与可审计 > 可复现可追溯 > 可解释与校准 > 闭环有效性 > 吞吐延迟 > 功能广度。当「上新模型」与「保证每条预测可追溯」冲突时，选后者。

### 技术栈

| 层级 | 选型 |
|---|---|
| 前端 | Vue 3 + TypeScript + ECharts |
| 后端 | Python FastAPI + Celery |
| 特征 / 模型 | RDKit · Mordred · LightGBM / XGBoost · PyTorch Geometric · BoTorch |
| 存储 | PostgreSQL · MinIO · Neo4j · Qdrant |
| 模型与数据版本 | MLflow · DVC / 内容寻址快照 |
| 部署 | Docker + Kubernetes（离线场景可降级为 K3s 单节点） |
| 监控 | Prometheus + Grafana + Loki + OpenTelemetry |

> 一期主力为树模型，**MVP 阶段无需常驻 GPU**；GPU 仅在二期引入生成模型 / 私有 LLM 后按需申请。

---

## 演进路线

| 阶段 | 重点 | 验收门槛 |
|---|---|---|
| 一期 MVP | 数据治理与 QC、版本化特征工厂、多任务树模型 + 校准区间 + 分组解释 + OOD、约束过滤下的贝叶斯优化、实验状态机与回写、Web 工作台、审计溯源 | **跑通 ≥2 轮完整闭环**，而非模型上线 |
| 二期 | 主动学习全闭环、增量训练与防遗忘、漂移自动重训与回滚、LIMS/ELN 双向对接、RAG 知识中心、多保真度融合 | 实验轮次较基线下降 ≥30% |
| 三期 | 多材料体系配置化扩展、MD/FEA 仿真集成、数字孪生材料卡片、供应链约束、跨项目建模 | 新体系接入靠配置而非新增服务 |

一期明确**不做**：生成模型、GNN、知识图谱、私有 LLM、LIMS 深度对接、跨站点同步（详见架构文档 ADR-12）。

---

## 开发约定与数据红线

- **配方数据严禁入库**：任何真实配方、实测性能、原材料批次 COA、客户项目数据都不得提交到本仓库。数据目录、表格文件、模型权重、密钥均已由 `.gitignore` 排除，提交前仍需人工确认。
- **不得依赖运行时外网**：私有化 / 气隙交付要求所有镜像、模型权重、依赖包可离线分发；禁止遥测上报与在线许可证校验。
- **预测结果必带溯源**：`model_version + feature_set_version + dataset_snapshot_id` 三元组，缺一不可。
- **特征定义单一来源**：训练与在线推理共用同一份特征代码与版本号，禁止两套实现。
- **文档与代码同步**：架构变更先更新 `docs/ARCHITECTURE.md` 与 ADR 摘要，再改实现，且文档与代码同批提交；破坏性 API 变更升版本并保留旧版至少两个迭代周期。
- **每轮迭代完整闭环**：目标 → ADR → 实现 → 验证证据 → 文档同步 → 上线检查 → 复盘，缺验证证据或文档同步不算完成（见迭代机制文档）。
- **AI 结果不等于可信结果**：语义断言、金丝雀配方集、golden set 回归是上线前置条件；降级时宁可少给功能，不给看似正常的错答案。
- **提交前自检**：`git status` 确认无数据文件、密钥与模型产物；文档类改动不引入无依据的性能数字。

---

## 下一步

R2 验收已完成（[`docs/architecture/R2-ACCEPTANCE-SUMMARY.md`](docs/architecture/R2-ACCEPTANCE-SUMMARY.md)），待办与状态见 [`docs/architecture/ITERATION_BACKLOG.md`](docs/architecture/ITERATION_BACKLOG.md)。R3 已交付三轮：

1. **R3 首轮 B05**：可配置 QC 阻断级规则引擎（§3.3 / §7.1，规则版本随快照冻结）+ 导入三路处置（放行 / 告警 / 阻断进失败样本库）+ 骨架步骤 1 收口
2. **R3.1 保留项 4/6**：骨架 step4/step8 改接 lifecycle 正式门禁（G0–G5，production-rel），`model_registry` 双 schema 合并为单一生命周期 schema
3. **R3.2 保留项 2/3**：CI 接入（三 job：七套件 + 契约校验 / PG 16 迁移执行验证 / 数据红线扫描）+ 001/002 迁移实机执行验证通过（22 项行为断言 × 2 轮）——期间揪出两处静态校验漏掉的真实缺陷（`calib_stat.window` 撞保留字、down 脚本 REVOKE 顺序）

B08 前端已启动（页面原型 + 五链路接入，见 `web/`）；其后 B10 权限矩阵细表
（本次 RLS / 角色行为断言可作回归底座）、B11 气隙离线包。R3 延续不做：真实数据接入测试环境、
多租户管理 UI、LIMS 对接、知识图谱、生成模型、GNN、私有 LLM。保留项与接续点见
[`docs/architecture/HANDOFF-TODO.md`](docs/architecture/HANDOFF-TODO.md)。

---

*本仓库为技术能力输出与项目交付的载体。架构文档中的阈值与指标目标为建议值，需在立项评审与客户基线确认后固化。架构演进以仓库内 `docs/ARCHITECTURE.md` 为准，变更记录见 `CHANGELOG.md`。*
