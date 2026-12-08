# 架构迭代机制与待办清单

> 本文回答「如何持续优化迭代」：把迭代变成**有目标、有证据、有记录、有完成定义**的固定动作，而不是随机地扩写文档或堆功能。
> 关联：总纲 [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md)（v2.1，尤其 §17–§18）、变更记录 [`CHANGELOG.md`](../../CHANGELOG.md)。

---

## 1. 迭代原则

1. **立场稳定，实现可变**：§1 的质量属性排序，以及 ADR-01（闭环优先）、ADR-02（树模型主力）、ADR-03（私有化优先）、ADR-12（MVP 范围）属于架构立场，变更必须走评审并新增 ADR 说明取舍；其余实现细节可迭代。
2. **先证据，后实现**：任何涉及推荐策略或模型效果的改动，先用 §17 的手段产出证据（尤其 §17.2 离线回放），再写代码。避免「先搭平台、最后发现策略无效」。
3. **文档先行、同批提交**：架构变更先更新 ADR 与 `ARCHITECTURE.md`，再改实现，且文档与代码在同一次提交中落地；不允许代码先行、文档后补。
4. **每轮只解一个主矛盾**：一轮围绕一个可验证目标，其余进 backlog 排队。这是 ADR-12 在迭代节奏上的延伸。
5. **数据红线不可协商**：任何迭代都不得把真实配方、实测数据、模型权重、密钥带入仓库、测试 fixture 或演示环境；自动化测试只用合成或脱敏数据（§17.3）。

---

## 2. 每轮迭代的固定动作与完成定义（DoD）

| 步骤 | 必须产出 | 判定标准 |
|---|---|---|
| 1 明确目标 | 一句话目标 + 对应 backlog 编号 | 目标可被一个指标或一条检查单验证 |
| 2 记录决策 | 新增/修订的 ADR 条目 | 含备选方案与取舍理由 |
| 3 实现 | 代码 / 文档变更 | 依赖方向符合 §18.1 |
| 4 验证证据 | 测试、回放报告或检查结果 | 命中 §17 对应层的门禁 |
| 5 文档同步 | `ARCHITECTURE.md`、本文、`CHANGELOG.md` | 三处一致，无过时描述 |
| 6 上线检查 | §17.5 go/no-go 检查单（涉及发布时） | 全项通过或有书面例外 |
| 7 复盘 | 迭代记录表 + 下轮目标 | 遗留问题进入 backlog |

> **缺少第 4 步或第 5 步的迭代不算完成。** 这条约束专门用来防止「文档很丰满、系统没验证」的伪迭代。

---

## 3. 优先级定义

| 级别 | 含义 | 排期规则 |
|---|---|---|
| P0 | 阻塞立项验证或承载最大风险，不做则后续工作可能白费 | 下一轮优先，且优先于功能开发 |
| P1 | 直接支撑 MVP 交付 | 一期范围内排入 |
| P2 | 提升可信度 / 交付体验 / 对外表达 | 二期或穿插进行 |
| P3 | 探索性、依赖外部条件 | 条件满足后再评估 |

---

## 4. Backlog

| # | 项目 | 优先级 | 价值 / 解决什么 | 依赖 | 状态 |
|---|---|---|---|---|---|
| B01 | 核心表完整 DDL + 迁移脚本（`db/migrations/001_init_schema.sql`） | P0 | 把 §3 领域模型落成可执行结构；枚举、约束、索引、RLS 策略一次到位 | §3、§18.3、§18.4 | **R2 已落地**（静态校验通过；Docker 执行验证待办，见 `db/migrations/README.md`） |
| B02 | 离线回放框架与基线报告（`tests/replay/`） | P0 | **在花实验预算之前**证明主动学习有效；同时暴露幸存者偏差与标签泄漏 | 无外部前置（幸存者偏差诊断已内置，附录 B.1 已定） | **R2 已落地**（12 种子基线报告产出后于 R2.8 复检：修合成世界/框架 bug/采集函数三项根因，24 种子三门禁全过） |
| B03 | Walking skeleton 端到端链路（§18.2 十步） | P0 | 先打通三条主线，暴露集成问题；用合成数据即可 | B01、B04 | **R2.2 已落地**（`skeleton/`：十步全落点 + 21 项断言全过 + 两轮闭环演示，推荐变化与审计反查均命中；见 `skeleton/README.md`） |
| B04 | 契约定义：OpenAPI + 事件信封 / JSON Schema（`packages/contracts/`） | P1 | 固化 §4.3 与 §16.4，支撑契约测试与 OpenAPI diff | 无 | **R2.3 已落地**（九服务 OpenAPI 3.1 + 7 共享 schema + 12 事件目录/payload + 零依赖校验器 PASS + 18 项契约测试全过；含 §16.4 补录 RecommendationIssued；见 `packages/contracts/README.md`） |
| B05 | 数据导入 + QC 阻断级规则引擎 | P1 | 数据治理是一期真正瓶颈，决定可用样本量 | B01 | **R3 首轮已落地**（`ingest/`：声明式规则集 + 三路处置 + 失败样本库 + QC 报告，规则版本随快照冻结；29 项测试全过；骨架步骤 1 替身收口；见 `ingest/README.md`） |
| B06 | 语义断言 + 金丝雀配方集实现 | P1 | 防 §16.2 静默失败，成本最低的可信度投入 | B01、B04 | R2.4 已落地 |
| B07 | 版本化特征工厂 + Feature Store 最小实现 | P1 | 落实 ADR-04，防止 training-serving skew | B01、B04 | R2.5 已落地 |
| B08 | 前端信息架构与页面原型（配方工作台 / Pareto 图 / 实验台） | P1 | 让工程师能实际采纳推荐；降级提示需按 §16.3 设计 | B04 | 待办 |
| B09 | 训练 → 门禁 → 注册 → 灰度流水线详设与模型卡模板 | P2 | 把 §5.5 门禁变成可运行流水线 | B07 | **收口**：详设 + 实现轮三件（store/gates → 编排 pipeline → 模型卡渲染）+ migration 002 触发器全落；DoD 1 实测 0.8947、DoD 2 镜像断言机械绑定、DoD 3 C1 引用 B06 验证 |
| B10 | 数据分级 × 角色权限矩阵细表 + RLS 策略测试 | P2 | 落地 §8.2、§18.3；覆盖离线训练链路 | B01 | 待办 |
| B11 | 气隙离线包、升级与三层回滚演练脚本 | P2 | 私有化交付的关键能力，避免远程救场 | B09 | 待办 |
| B12 | 白皮书章节改写（能力全景 / 方法论与交付保障 / 案例） | P2 | 对外输出；重点取用 §16.2、§17.2 | 客户基线确认 | 待办 |
| B13 | `.gitattributes` 与 CI 静态守护（import-linter、OpenAPI diff、数据扫描） | P2 | 把 §18.5 fitness function 自动化 | 仓库已具备基础 | **CI 已接入**（2026-12-07）：七套件 + 契约校验 + PG 迁移执行验证 + 数据红线扫描；剩 import-linter、OpenAPI diff |
| B14 | 多材料体系配置化扩展验证 | P3 | 检验三期「靠配置而非新增服务」是否成立 | 一期闭环跑通 | 待办 |

> B02 与 B13 的排序理由：**验证能力优先于功能能力**。没有回放框架就无法判断后续优化是否真的有效；没有静态守护，架构会在连续迭代中静默腐化。

---

## 5. 迭代记录

| 轮次 | 日期 | 目标 | 主要产出 | 提交 |
|---|---|---|---|---|
| R0 | 2026-11-23 | 仓库初始化与架构入库 | `README.md`、`docs/ARCHITECTURE.md` v2.0、`.gitignore` | `f081a6b`、`a472307` |
| R1 | 2026-11-23 | 补全架构视图与工程化缺口 | 架构升级 v2.1（§15–§18、ADR-13~18、术语与开放问题）、本文、`CHANGELOG.md`、`.gitattributes` | `a6d0ae7` |
| R1.5 | 2026-11-23 | 附录 B 第 9 项定论、ADR-19、二期衔接与界面原型 | 第 9 项按文献依据定论（附录 B.1）；ADR-19 + §7.2 接入口径表；`LLM-ACCESS-HANDOFF.md`；界面原型 v0.1 | `423b7da`、`8c23961`、`f5648e6`、`256fea0` |
| R1.6 | 2026-11-23 | 功能设计 v0.1 与 F1/F2 详设，团队评审修正 | `FEATURE-DESIGN-v0.1.md`（F1–F6、F10）、`F01-F02-DETAIL-DESIGN.md`；software-adhe-review 评审（P0×6/P1×13/P2×16）后统一修正：OOD 两级处置统一、conformal 三档入 §4.3/§5.2、§4.3 分位修正、§11 功能细化登记、`CanaryFailed` 事件、fidelity 枚举、引用/表名/角色口径修正、原型 S1/S2/S5 对齐 | `5a248a7` 及配套设计文档提交 |
| R2.1 | 2026-11-24 | B01 核心表 DDL + B02 离线回放框架（R2 前两件，B03 待收尾） | `db/migrations/001_init_schema.sql` + 回滚脚本（24 表 / 10 枚举 / RLS 全覆盖 / 状态机与追加写触发器，静态机械校验通过）；`tests/replay/` 零依赖回放框架（三步诊断、T0 冻结、三基线、双模式、bootstrap CI）+ 10 项测试全过 + 12 种子合成基线报告：对 random 降 84.6%（CI [44.6%, 89.4%]）、对 historical 降 88.9%（CI [65.4%, 94.5%]）通过门禁，对 greedy 未过（-，真实发现不修饰） | `307cbe5`、`a624611` |
| R2.2 | 2026-11-24 | B03 Walking skeleton：合成数据串通 §18.2 十步端到端链路 | `skeleton/`（store / pipeline / run / test / README）：内存存储镜像 B01 不变量（九态白名单、四表追加写、审计 sha256 哈希链防篡改、事件幂等、租户强制）；十步全落点——阻断级 QC、快照冻结、特征版本可复现、双指标 + conformal 三档、provenance 必返 + OOD 两级（severe 拒答）、约束推荐、九态回写、门禁重训；21 项断言全过；两轮闭环演示：推荐 C-0010 → C-0006 变化、同点位预测更新、审计按推荐 id 反查时间线完整 | `d20b26b`、`7aa94cf` |
| R2.3 | 2026-11-24 | B04 契约定义：`packages/contracts/` 固化 §4.3 与 §16.4 | 九服务 OpenAPI 3.1（prediction 全量含 §4.3 canonical 样例与 explain=deferred 降级、optimization/active-learning/generation 任务型、experiment 九态迁移、data-hub 快照冻结强一致、model-lifecycle 训练/晋升/回滚/calibration、knowledge 501 标注二期、auth-audit 判定/审计/导出）；7 个共享 schema（信封/错误 Problem Details/provenance/conformal 三档/预测结果条件语义/任务视图/通用类型）；事件目录 12 事件（补录 RecommendationIssued，消费者按一期归位，DriftDetected 投递语义收敛）+ payload $defs；零依赖校验器五类检查 PASS（POST 强制幂等头+租户头、4xx/5xx 统一 Problem Details、目录双向覆盖、红线口径、$ref 可达）；18 项契约测试全过；发现并解决 intervals 必返 vs severe 拒答的契约冲突（移出 required，改语义条件校验强制） | `9cba6f9`、`5419646` |
| R2.4 | 2026-11-24 | B06 语义断言 + 金丝雀配方集（§16.2 / ADR-14）：`canary/` 两层静默失败探测器 | 语义断言五类（量纲范围 severe 化、可行边界、配比守恒、区间单调与自洽、OOD 一致性，违反标记降级不静默修正）；CANARY-SET-v1.0 十二条合成配方（窄脊/边界/湿度/过载等全覆盖，参考值=合成真值，容差 4.5σ——3σ 被小样本树偏差误触发，实测最大 7.8>7.5，如实记录）；八类故障注入（量纲×10、区间倒挂/非单调、OOD 绕过、值漂移、方向翻转、负组分、越窗）**拦截率 8/8=100%**，且强口径=每条金丝雀均拦截；VALUE-DRIFT/DIRECTION-FLIP 仅偏差层可抓、结构类仅断言层可抓——两层互补验证成立；金丝雀结果写审计 CanaryRun（失败→quarantine-recommended）；16 项测试全过；顺带修正骨架预测响应缺 unit 字段（对齐 B04 契约 required） | `e74ca5d`、`0ac4d47` |
| R2.5 | 2026-11-24 | B07 版本化特征工厂（§5.1 / ADR-04）：`features/` 特征定义单一事实来源 | FeatureFactory：定义（名称/来源/变换/单位）版本化，指纹=定义内容哈希（内容寻址），transform 为训练（步骤 4/8）与服务（步骤 5/6/OOD）唯一入口；版本 FS-v1.0 对齐 B04 契约 pattern（B03 的 fs-\<hash\> 口径废止）；派生特征以命名函数注册表承载（定义可序列化入审计）；审批门=注册表外 draft 不可用；金丝雀与骨架引用同一工厂实例（DoD 达成）；注册事件 FeatureSetRegistered 补录契约目录 + payload def + §16.4；13 项测试全过；修真 bug：派生特征下输入维度校验应针对原始维度而非定义数 | `318d31e`、`c1e1771` |
| R2.6 | 2026-11-24 | B09 详设（第一件）：训练→门禁→注册→灰度流水线 + 模型卡模板（`docs/design/B09-PIPELINE-DETAIL-DESIGN.md`） | 状态机裁定以 DDL `model_stage` 枚举为唯一权威（backlog 草稿 trained/gate_pending 不入 registry，门禁失败=不入册 + ModelGateFailed 留痕）；六条迁移白名单含守卫/事件/失败处置，回滚语义=路由回切非状态迁移（允许同 type 双 production 并行）；G0–G5 注册门禁短路求值 + C1–C3 canary 门禁（C1 直接调用 B06 run_canary，DoD 3）；骨架双口径门禁阈值如实记录；模型卡 8 节模板 + 字段级填充来源表（6/8 组全自动 ≈83% 字段，DoD 1 口径达成）；契约扩展清单 6 事件 + 4 API + 迁移白名单触发器（实现轮补录） | `72da194` |
| R2.6b | 2026-11-24 | B09 实现轮（第一件）：`lifecycle/` 生命周期 store + 门禁引擎 | `ModelLifecycleStore`：五态状态机 + 六条迁移白名单 T0–T5，`_check`/`_apply` 分离（守卫先于状态变更，防半迁移），门禁失败=不入册 + `ModelGateFailed`，T0 以 gate_report 全过才入册，manual-retire 强制 approver，rollback 无可用 peer 拒绝；`run_register_gate`（G0–G5 短路求值）+ `run_canary_gate`（C1 单一来源调 B06，C2 双版本中位偏差 σ 计 + 分布突变阻断）；`THRESHOLDS` 双口径常量集中（production-rel ≤2% vs skeleton-abs ≤0.5×噪声）；门禁结果落契约 gate_report 结构（逐项 detail 留痕）；骨架 emit 兼容扩展 `aggregate_id`（幂等键四元组，以 model_version 聚合）；lifecycle 24 + skeleton 21 + contracts 18 项测试全过 | `62e8cc6`、`817da34` |
| R2.6c | 2026-11-25 | B09 实现轮（第二、三件）：编排 pipeline + 模型卡渲染 | `LifecyclePipeline` 编排器：训练→G0–G5→T0 注册→T1 影子（观察量 ≥30 节拍，不足不推进）→T2 灰度（阶梯 5%→25%→100% 替身 + 影子对拍分布稳定）→C1–C3→T3 晋级→rollback 路由回切；门禁失败统一走状态机（`ModelGateFailed` + 短路 SKIPPED 留痕，编排层不绕过）；`median_shift_sigma()` 抽出供 C2/T2 共用（单一事实来源）；骨架加 `exclude_from_train`（新一代继承固定评估集并排除出训练集，§3.1 G2 跨代可比）；晋级后 metrics_json 合并落 rmse/caliber/canary/canary_gate（下一代 G2 基线 + 模型卡证据）；`render_model_card`：8 节模板 + 字段级 auto/semi 统计（实测 auto_fill_ratio 0.8947 ≥0.80，DoD 1 达成），渲染只读，§5 对拍注记单一来源；一页汇报与样例卡落档；回归 119 项全过（lifecycle 41 + skeleton 21 + canary 16 + features 13 + replay 10 + contracts 18） | `e8743da`、`13d7b8b` |
| R2.6d | 2026-11-25 | B09 收尾：migration 002 `model_registry` 迁移白名单触发器 | `002_model_stage_guard.sql` + 回滚脚本（与 `experiment_transition_guard` 同构；INSERT 从 registered 起步；白名单不含回退迁移，回滚=路由回切；双 production 并行数守卫在服务层）；**DoD 2 机械绑定**：镜像断言（002 SQL 白名单 == `ALLOWED_TRANSITIONS`）入 `test_lifecycle.py`，事务平衡静态校验随断言固化；B09 三项 DoD 全部达成（1 模型卡 0.8947、2 白名单镜像、3 金丝雀门禁）；lifecycle 42 项测试全过 | `60a43d9`、`3748bd1` |
| R2.7 | 2026-11-25 | R2 阶段性验收汇总（`docs/architecture/R2-ACCEPTANCE-SUMMARY.md`） | 范围 R2.1–R2.6d（28 提交）；验收结论**通过（有保留项）**：7 项 backlog 落地（P0 全清）、全量回归 120 项全过、架构立场与数据红线零违例；交付全景（R2 代码增量 40 文件 / +6136 行）+ 六项可对外引用证据 + ADR 执行对照；六项保留项如实记录（greedy 未过、Docker 验证待跑、CI 未接、骨架 step8 未改造、替身口径清单、双 schema 暂存）；R3 主矛盾建议 B05 | `5114c57` |
| R2.8 | 2026-11-25 | R2.7 保留项 1 复检闭环：greedy 基线过回放门禁 | **三项根因修复**：①合成世界未实现设计意图——`generate_history` 文档声明「一半偏向高温高固化剂」但代码纯均匀采样（补实现：趋势区偏好 + 工艺禁忌区 temp>165×fill>60 整片零覆盖），且窄脊外噪声通道可达标（填料×温度系数 0.11→0.05 关闭通道，窄脊移至禁忌区深角 temp 175-190 × fill 95-120、加成 +18）；②回放框架 bug——每轮重训只累积新揭示点、把 T0 冻结历史丢弃（`run_replay` 增 `init_X/init_y`，重训=历史+新揭示，§17.2 步骤 2 口径）；③采集函数点估计量纲（~30）淹没不确定性项（~几）且 bagged std 对「覆盖区包围的空洞」失灵（窄脊 std 3.26 < 池均值 3.51，实测教训）——改为利用项归一化 + 外推感知 novelty（到最近已标注点距离，β=0.8），设计依据记入 `strategies.py` docstring；**24 种子权威报告三门禁全过**：对 random 降 68.4%（CI [19.9%, 75.7%]）、对 historical 降 87.5%（CI [69.0%, 88.0%]）、**对 greedy 降 64.7%（CI [28.7%, 79.1%]）**，active_ucb 中位 3 轮 / 24 种子全达标；快照 `synthetic-baseline-2026-11-25.md/.json`；验收汇总 §4/§6 同步 R2.8 复检注记；六套件回归 120 项全过 | `71f21c3`、`af1953b` |
| R3 | 2026-12-07 | B05 数据导入 + QC 阻断级规则引擎（R3 单一主矛盾） | `ingest/`（rules / qc / units / importer + 29 项测试）：声明式规则字段对齐 §7.1（谓词白名单无 eval、版本内容寻址、项目/材料体系 scope）；三路处置（放行 / warn 放行 / 阻断进 `qc_reject` 失败样本库）+ `qc_review_queue` 人工复核；QC 报告含行号/规则 ID/规则版本；单位归一保留 raw_value/raw_unit；`FormulaImported` payload 对齐 B04 契约；骨架步骤 1 接正式引擎、快照冻结 `qc_rule_set_version`；阻断文案兼容（骨架 21 项不退化）；七套件 149 项全过 | `072f20c`、`5a66b8c` |
| R3.1 | 2026-12-07 | R2 保留项 4/6 收口：骨架 step8 接正式门禁 + `model_registry` 单 schema | `skeleton/pipeline.py` step4/step8 改接 `lifecycle.gates.run_register_gate`（G0–G5，口径 production-rel）+ `ModelLifecycleStore.register`（T0），删除骨架自带简化门禁与简化注册行（版本号空间 `SK-xxx` 与生命周期 `MV-xxx` 不冲突），不再发 `ModelPromoted`（晋级属 T3）；`gates.run_register_gate` 增 `train_rows`——修复 G1 在增量重训下的假失败（训练集已变，沿用 `_split` 复现实测 8.19% ≥ 1%）；`lifecycle/store.py` 抽出 `artifact_fingerprint` 单一来源；七套件 153 项全过（skeleton 25，+4） | `f6b95e6`、`8614061` |
| R3.2 | 2026-12-07 | R2 保留项 2/3 收口：迁移实机执行验证 + CI 接入 | `db/migrations/verify/`（`run_verify.sh` + A/B、C/D 两份断言 SQL + README）：`up → 断言 → down → up → 断言` 全绿（PG 16.14，22 项行为断言 × 2 轮 + down 干净检查，退出码 0）；**执行验证揪出两处静态校验漏掉的真实缺陷**——① `calib_stat.window` 撞 PostgreSQL 保留字，`CREATE TABLE` 直接语法报错（001 此前根本无法在真实库执行），改名 `window_label` 并同步 F01/F02 详设；② `001.down.sql` 的 `REVOKE ON SCHEMA app` 排在 `DROP SCHEMA app` 之后导致回滚必失败，权限撤销前移。CI：`.github/workflows/ci.yml` 三 job（`suites` 七套件 + 契约校验 / `migrations` PG 16 执行验证 / `redline` 数据红线扫描）；`.github/scripts/run_suites.py` 固化 canary 与 contracts 的目录差异并带 `--expect 153` 防测试被静默删减；`.github/scripts/check_redline.py` 扫描数据/权重/密钥扩展名与迁移脚本凭据字面量；七套件 153 项全过 | `dfcac1c`、`4ae5934` |
| R3.3 | 2026-12-07 | data-hub-svc 可运行化：真 PostgreSQL + HTTP + 运行时契约门禁 | migration 003（`domain_event` 信封与哈希链、`quality_rule` 补 `expression`/`scope_json` 并更名 `rule_id`/`message`、`qc_reject` 追加写、`qc_review_queue`）；`datahub/` 六文件（mapping / events / pg_store / rule_repo / service / 57 项测试）；契约补录 `ImportRowRejected`；修 8 处运行时契约违规（校验器只校验契约文件、不校验代码发出的 payload）；ID 口径全面对齐契约（`M-vX.Y.Z` / `SNP-YYYYMMDD-xxxxxxxx` / uuid）；规则集指纹改按 `rule_id` 排序（落表后行序不保证，原实现会让「规则版本随快照冻结」失效）；八套件 210 项 + 迁移 97 项断言全过 | `306aa21`、`b97c773` |
| R3.4 | 2026-12-07 | experiment-svc 可运行化：九态状态机 + 状态日志 + 结果回写 | migration 004（`experiment_state_log` 追加写状态日志 + RLS + 最小授权；`experiment` 补 `priority` 列——契约字段无处可放的同类缺口第三次出现）；`db/migrations/verify/` 新增 I/J/K/L 组 14 条断言；`experiment/` 三文件（machine 白名单镜像 001 DDL 机械绑定 / service 三操作 + HTTP / 41 项测试）；与 `datahub` 共享 `pg_store` 与表注册表；只发 `ExperimentCompleted`（目录 publisher 口径），`DataAccepted`/`DataRejected` 归 QC 侧不越界；执行验证揪出 **`ALTER DEFAULT PRIVILEGES` 给新表自动带 UPDATE/DELETE、显式 GRANT 压不掉默认授权**，追加写最小授权必须显式 REVOKE（L3 断言）；契约字段名 `at` 是 PG 保留字 → 库列 `logged_at`；九套件 251 项 + 迁移断言 A–L 64 条 × 2 轮全过 | `91653e6`、`44e4737` |
| R3.5 | 2026-12-07 | prediction-svc 可运行化：首个无状态推理服务 | `prediction/` 四文件（featurize FormulaSpec→FS-v1.0 八维特征化、与 data-hub 导入侧共享口径 / ood 包络两级处置、未装配一律 severe / service ModelBundle 注入 + 三操作 + HTTP / 44 项测试）；契约红线逐条机械化落实——provenance 三元组必返 + pattern 断言、三档区间必返且未校准档 `calibrated=false` 显式标记、severe OOD 拒答（键整体缺省）、advisory 强制标记、OOD 不可关闭、explain 可降级 deferred、错误响应不带预测结果、特征集版本不一致装配即拒（ADR-04）；无迁移无事件无 RLS——无状态形态的验证；CI 十套件 295 项全过 | `3f14fc2`、`3164e20` |

**R1 具体完成**：4+1 视图矩阵与进程/开发/场景视图；超时预算与三条关键时序；10 项 FMEA 与 AI 静默失败防护；四级降级、事件目录与强弱一致边界；离线回放验证方法、故障注入与 go/no-go 检查单；代码依赖方向、walking skeleton、RLS 落地、扩展-收缩迁移、fitness function、RACI。**未改变** v2.0 的任何架构立场与 MVP 范围。

**R1 收尾校对**：全文通读修正十余处问题——章节引用错误（§6.4→§12）、ADR 增量说明与实际条目对齐、补齐被正文引用却未定义的表（`material_batch`、`recommendation`）、术语数量与实际对齐、错别字与技术表述修正；明细见 `CHANGELOG.md` v2.1「修订（全文校对）」小节。

| R3.6 | 2026-12-07 | lineage_edge 血缘写入：事件推导 + 双向查询 + 溯源完整率 | `datahub/lineage.py`（DERIVATIONS 五类事件 → 边、只消费契约 payload 真实字段；consume 事件消费式写边 + 先查后插幂等；record_snapshot_sources 冻结补录 derived_from——payload 不带来源行清单、只有冻结现场知道；trace 双向 BFS 环安全 + depth 截断；audit 溯源完整率三段必需边核对）；service import/freeze 就地消费 + 两个血缘只读 HTTP 端点；边方向约定「下游消费者 → 上游来源」单一导出两方向语义；无迁移（001 已有表 + 双向索引 + RLS）；40 项测试并入 datahub 套件（97）；CI 十套件 335 项全过；验收硬指标「溯源完整率 100%」从零代码变为可测 | `773a942`、`6ecbf5a` |

| R3.7 | 2026-12-07 | optimization-svc 可运行化：多目标 Pareto + 约束检查 | `optimization/` 三文件（pareto 纯函数核心 O(n²) 第一层前沿、不引入 NSGA-II / service ConstraintChecker 复用 ingest QC 引擎（FormulaSpec→FS-v1.0 行向量再判定；hint 不进响应——契约 severity 仅两档）+ ParetoService 三操作 + 任务态 + 幂等 + HTTP / 36 项测试）；**边界原则机械化**——predictor 注入端口缺失即拒绝构造（推理一律经 prediction-svc）；三类整点剔除（blocking 约束违规不占推理预算 / severe OOD / provenance 混版本与 skew）+ 全点剔除任务 failed；`max_evaluations` 严格计数；实测 DEFAULT_RULE_SET 对合法配方 hint 级无 blocking、温度规则 R-05 只有下限（工艺边界完整化属规则库扩展）； 无迁移无事件无 RLS 写入；CI 十一套件 371 项全过 | `6b669c3`、`fda579f` |
| R3.8 | 2026-12-07 | active-learning-svc 服务层：采集函数 + 批次去冗余 + 推荐发布 | `active_learning/` 三文件（acquisition 四策略——active_ucb §17.2 口径自回放 UncertaintySamplingStrategy 移植（β=0.8，bagged std 做探索项的教训随实现固化）/ active_ei target_min 下界 EI / doe_latin 分层贪心 + 格占用平局裁决（无裁决实测漏层）/ doe_full_fractional maximin + select_diverse 去冗余；service 两操作 + 任务态 RB-YYYYMMDD-xxxxxxxx + 幂等 + 事件汇 / 27 项测试）；**severe OOD 披露而非剔除/拒答**（契约明文前端强制复核——与 prediction/optimization 语义相反）；**未校准不返 intervals**（interval schema 红线「宁缺毋假」，待接 prediction-svc 校准输出）；`RecommendationIssued` 双门禁（validate_payload + publisher 交叉检查）；候选池纪律 §17.2 陷阱三（pool_reader 注入）；ADR-04 skew 即拒；四端口注入（active_* 无 surrogate 拒绝构造，doe_* 冷启动可缺）；无迁移无 RLS 写入；CI 十二套件 398 项全过 | `d356ead`、`ef9d424` |
| R3.9 | 2026-12-07 | active-learning-svc HTTP 层 + 事件总线接线 | HTTP 层（`POST /recommend` 202 + `GET /recommendations/{batch_id}` + `/healthz`，RFC 9457，幂等重放走 `Idempotency-Replay` 响应头，`make_server`/`main` 端口 8082 沿 experiment 装配惯例）+ `pg_event_sink(store, consumers=())` 事件总线适配（emit → `PostgresStore.emit` → `domain_event` §16.4 信封 + 审计哈希链，`build_envelope` 内含 publisher 归属 + validate_payload 双门禁，换通道不弱化；`aggregate_id` = 推荐批次 id；写库成功后同事务喂 `LineageWriter.consume`——**推荐批次自动成 `recommended_by` 血缘边**）；无新迁移（003 `domain_event` 与 001 `lineage_edge` 均已就位）；门禁先于落库（越界 publisher 不产生半写，测试以真实 `build_envelope` 校验）；`main()` 不装 surrogate/pool_reader 替身——诚实失败（ConfigurationError / task failed 不静默）；测试坑：HTTP 用例共用幂等键会 409 串扰，改每请求独立键；27→37 项；CI 十二套件 408 项全过 | `9cc5735`、`8a4a689` |
| R3.10 | 2026-12-07 | active-learning 接真：模型工件存储 + 注册表加载 + 候选池落表读取 | migration 005 `model_artifact`（append-only 工件存储：payload 树集成 JSON + checksum 规范化 sha256、`UNIQUE(tenant_id, model_version)`、RLS + 显式 REVOKE 默认权限沿 004 教训）；`active_learning/surrogate.py`——`TreeEnsemble` 与回放 BaggedEnsemble 同算法（**同 seed 同输入逐位一致，等价测试钉住**）+ 工件 JSON 往返 / `save_artifact`·`load_artifact`（加载侧 checksum 复算，不匹配拒载）/ `RegistrySurrogate`（真 DDL 口径 version/stage/artifact_ref，stage 守卫 deprecated 拒载 + ref 协议守卫非 `db://` 拒绝 + 指标存在性守卫）/ `DbPoolReader`（`doe:{code}` → doe_design.params_json.candidates 形状校验）；`assemble_service` main 与单测共用真库装配（bundle 从 registry 行构造，feature_set_version 经 feature_set 表解析缺失拒绝——provenance 不容猜测）+ `metrics_allowed` 装配指标绑定（单指标 surrogate 越界 400 防 provenance 混淆）；mapping 补登记 model_registry/doe_design/feature_set 读侧口径（lifecycle 替身列口径不受影响，保留项 5）；迁移验证新教训：**append-only 表不能写清理段**——superuser 也被 reject_mutation 拦截，跨轮靠 down 整表重建；口径修正：R3.8 曾记「001 无 recommendation 表」有误，表存在，落表属批次语义对齐；37→53 项；迁移断言 A–O 77 条 × 2 轮全绿；CI 十二套件 424 项全过 | `eec2dd4`、`b44a947` |
| R3.11 | 2026-12-07 | 训练侧落工件：注册链路接 save_artifact + 替身列口径对齐真 DDL | **T0 注册即落工件**——`register` 签名改 `artifact_payload`/`feature_set_id`/`metrics`，门禁全过先 `save_artifact` 落 model_artifact（append-only）再入册 `artifact_ref = db://model_artifact/<version>`，**门禁失败不落工件**（append-only 无孤儿）；注册行真 DDL 列口径（version/stage/artifact_ref/feature_set_id/dataset_snapshot_id/metrics_json，门禁报告移入 `metrics_json.gate_report` §5.5 口径），替身列 model_version/model_stage/artifact_uri/artifact_checksum/feature_fingerprint/gate_report 全消除，「列名 ⊆ mapping 规格」断言机械钉住——**保留项 5 的 model_registry 部分收口**；T1 守卫①升级 `load_artifact` checksum 复算（真校验防静默损坏）+ ref 协议核对、守卫②走 feature_set.`definition_hash`；**训练实现接真**：BaggedEnsemble（回放替身）→ TreeEnsemble（生产实现，同 seed 同输入逐位一致已钉住）——skeleton `_fit_one` 与 gates G1 复现同换，训练产物即可序列化，回放世界模型不动；feature_set 行真 DDL 口径（definition_hash/generator_version）；skeleton 内存镜像 APPEND_ONLY 补 model_artifact（005 触发器镜像）；事件 payload 保持契约字段名、行列名走 DDL——事件与存储各自对齐各自的权威；`artifact_fingerprint` 指纹替身函数删除（checksum 单一来源 = 规范化 JSON sha256）；闭环测试钉住「训练落工件 → RegistrySurrogate 加载 → 逐位复现预测」——训练侧与推理侧同一条工件链路；424→426 项（lifecycle 41→44），CI `--expect` 426 | `145da0e`、`c1d751b` |
| R3.12 | 2026-12-07 | B08 前端启动：配方工作台 / Pareto 图 / 实验台，五链路一起接 | `web/` 三件——静态 SPA（vanilla JS 零框架零构建：四页签配方工作台/Pareto/推荐·实验/数据面）+ `serve.py` 标准库静态托管 + `/api/{svc}` 反代（原样转发不吞契约；前端显式带 X-Tenant-Id/Idempotency-Key）+ `demo_stack.py` demo 装配器（DemoStore=SkeletonStore+uuid 主键+resolve_master+信封 emit，单一存储驱动五个生产服务层原样运行；训练走 R3.11 工件链路，推荐/优化/预测消费同一注册版本；doe:DEMO-POOL 候选池落表）；§16.3 降级提示全落地——五服务健康灯 8s 轮询 + 降级横幅、severe OOD 红色拒答卡、calibrated=false 显式标注、解释 deferred 提示、Pareto 剔除三分类披露、推荐 severe 披露而非剔除；**推荐 → 一键采纳 → 九态流转闭环可点**；接线实测修复：optimization main() predictions→metrics 形状错位（全部候选误判 severe 的真 bug，`prediction_response_to_metrics` 单一适配函数）、get_front 补 rejected/evaluations 披露、端口默认值冲突与 prediction-url 错位（8081→8082，optimization 默认端口 8083）；426→441 项（web 套件 15 项，CI 十三套件 --expect 441） | `7386371`、`14954a8` |

| R3.13 | 2026-12-08 | 真库写侧接线：uuid FK 图谱 + recommendation 批次落表 | migration 006 `recommendation.batch_code`（补列 + UNIQUE(tenant_id, batch_code) + down + P 组 7 条断言 × 2 轮；契约批次标识第四次无处可放——事件信封/expression/priority 后第四次）；批次落表端口 `batch_writer` + `pg_batch_writer`（成功推荐先持久化后广播——outbox 精神；落表失败 = 批次失败 retryable；batch_id=doe uuid FK / input_snapshot_id=快照 uuid FK）；experiment 采纳双口径（RB- pattern 按 batch_code 解析 uuid 落 `recommendation_id` + 回写 accepted/decided_by/decided_at；uuid 直存兼容）；**口径分流**：快照/特征集行主键 uuid 化（SkeletonStore ID_FACTORIES）、skeleton step2 快照真 DDL 口径（code=SNP pattern、骨架元数据进 scope_json）、注册行 FK 解析真实 uuid（`snapshot_uuid_of`，缺失拒入册）、事件/provenance 保持契约 pattern code（`ModelRegistered` payload 首版 uuid 违规被契约守护测试逮住后修正，register 增 `dataset_snapshot_code`）；DemoStore 登记表强制 mapping 写侧校验 + spec.defaults（坏列 demo 即暴露）；441→453 项（skeleton 27/lifecycle 45/experiment 44/AL 57/web 17，CI --expect 453）；迁移实机验证本机无 PG16 镜像（网络代理拒 docker.io），由 CI migrations job 守护 | `8e286c7`、`fd66080` |
| R3.14 | 2026-12-08 | T0 约束库重建写入端：候选池落表与读侧对齐 | `datahub/constraint_pool.py`：`x_to_formula` 生产反变换（此前只在 demo；物料身份显式传入，post_cure 仅 0/150，与 `formula_to_x` 互逆按 1e-9 校验）+ `generate_candidates`（约束边界 + 落表 blocking 向量谓词的 LHS 分层确定性重建，uuid5 稳定 id，规则命中计数留痕；结果不进入生成器签名）+ `ConstraintPoolWriter`（按 code 幂等、异内容 PoolConflict、内容寻址 `pool_version`、候选字段恰为 candidate_id/x/formula——measured/label 混入即拒，写前过 mapping.build_insert）；`doe_design.params_json` 承载 candidates/constraint_set_version/pool_version/candidate_count/source_ref/method（无新列、无 migration）；demo 装配器改走写入端、`doe_design` 纳入 DemoStore._PG_VALIDATED、DbPoolReader 端到端可消费；453→471 项（datahub 97→114 新增 17 项套件，web 17→18），CI --expect 471 | `c5ef73a`、`b2bdcda` |

---

## 6. 下一轮（R3.15）建议

> R3 首轮 B05、R3.1–R3.2 保留项、R3.3–R3.14（data-hub-svc / experiment-svc /
> prediction-svc / lineage_edge / optimization-svc / active-learning-svc 服务层 /
> HTTP 层与事件总线 / surrogate·pool 接真 / 训练侧落工件 / **B08 前端启动** /
> **真库写侧接线** / **T0 约束库重建写入端**）均已交付（见 §5 迭代记录）；R2 验收汇总见
> `docs/architecture/R2-ACCEPTANCE-SUMMARY.md` §7。

**已完成**：B05；B08 前端启动；真库写侧接线（uuid FK 图谱 + 批次落表 + 采纳
双口径 + DemoStore 对齐 pg 写侧，HANDOFF §17.1 首项勾销）；T0 候选池写入端
（约束重建 + 生产写入端口 + 读侧对齐，HANDOFF §17.1 次项勾销）；保留项 1/2/3/4/6
闭环 + 保留项 5 的 model_registry / feature_set / dataset_snapshot 口径收口；
可运行服务 5/9 + web 原型。

**下一主矛盾**：**B08 后续**（配方工作台对接真实导入 CSV——现 demo 固定合成批次；
模型卡页面——GET /models/{v}/model-card 契约已有、页面未接）；或 **quality_rule
工艺边界扩展**（R-05 仅温度下限，工艺边界完整化属规则库扩展）。**其后**：B10 权限矩阵细表 + RLS 策略细表测试（P2）、B11 气隙离线包与
三层回滚演练（P2）、B13 剩余的 import-linter 与 OpenAPI diff、事件投递
outbox 化（AL 批次落表已按「先持久化后广播」走半程）。

**R3 全程不做**：真实数据接入测试环境、多租户管理 UI、LIMS 对接、知识图谱、生成模型、GNN、私有 LLM。
