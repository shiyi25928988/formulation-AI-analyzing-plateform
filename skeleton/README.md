# Walking Skeleton（B03 / R2.2）

§18.2 十步端到端链路的可运行最小实现。目标：先把三条主线各打通一次，
暴露集成问题而非算法问题——验收要点是**下一轮推荐确实发生变化**且**审计可反查**。

## 快速开始

```bash
python skeleton/run_skeleton.py      # 十步演示（退出码 0 = 闭环打通）
python skeleton/test_skeleton.py -v  # 25 项十步验收断言
```

零第三方依赖；合成数据全部复用 `tests/replay` 的合成材料世界（单一事实来源，
协同窄脊 + 实验噪声），数据红线合规。

## 与 §18.2 十步的逐条对照

| 步骤 | 架构要求 | 骨架落点 | 依据条款 |
|---|---|---|---|
| 1 | 脱敏配方 CSV → 导入 + 阻断级 QC | `step1_import`（已接 B05 `ingest/` 正式引擎：规则集判定 + 三路处置 + 失败样本库 + QC 报告；快照冻结规则版本；`qc_check_row` 仅保留兼容签名） | §7.1 / B05 |
| 2 | 版本化快照 + 单位归一 | `step2_snapshot`（快照 append-only；R3.13 真 DDL 口径——行主键 uuid、契约标识 SNP pattern 走 code、骨架元数据/QC 冻结进 scope_json） | §3.5 |
| 3 | 特征工厂固定 feature_set_version | `step3_feature_set`（清单+归一参数的稳定哈希，可复现；feature_set 行真 DDL 列口径 `definition_hash`/`generator_version`，R3.11） | §5.1 / ADR-04 |
| 4 | 双指标训练 + conformal 校准 | `step4_train`（tg_like + lap_shear_like；split-conformal 三档 0.50/0.70/0.90；训练后走 G0–G5 门禁 + T0 注册；**R3.11 训练实现 = TreeEnsemble 生产 surrogate**，训练产物随注册落 model_artifact 工件） | §5.2 / §5.5 |
| 5 | 单点预测：数值+区间+溯源+OOD | `step5_predict`（provenance 三元组必返；advisory 标记不直接采纳；severe 拒答无数值；预测落 append-only 日志） | §4.3 |
| 6 | 约束过滤下的批次推荐 | `step6_recommend`（可行性+原材料可得+未做过过滤；不确定性采样；推荐带 provenance） | §5.4 |
| 7 | 录入实验结果 → QC → 新快照 | `step7_writeback`（九态状态机逐态迁移；QC 不过→REJECTED 进失败样本库，原因留档不回退） | §6.1 |
| 8 | 触发重训，门禁通过 → 新版本 | `step8_retrain`（固定评估集可比；门禁单一来源 `lifecycle.gates.run_register_gate`，production-rel 口径；不过=不入册 + `ModelGateFailed`，旧版本继续服务） | §5.5 / B09 |
| 9 | 下一轮推荐与上一轮不同 | `step9_compare`（同点位预测更新 + top1 候选变化 + 模型版本递进） | B03 验收 |
| 10 | 全过程审计可反查 | `step10_audit`（sha256 哈希链逐条可验、可发现篡改；按推荐 id 反查时间线） | §16 / §18.2 |

## 镜像的不变量（store.py ↔ 001_init_schema.sql）

1. **追加写**：`formula_version` / `audit_event`（DDL 触发器）+ `prediction_log` / `dataset_snapshot`（§3.5 语义）+ `model_artifact`（005 触发器，R3.11 镜像）——UPDATE/DELETE 直接拒绝
2. **状态机白名单**：`app.experiment_transition_guard` 逐条镜像；起始必须 RECOMMENDED
3. **审计哈希链**：逐条 sha256 链接，篡改必被发现（静默失败第三层防护的替身）
4. **事件信封**：至少一次 + 幂等（`event_id` 去重），事件名与 §16.4 目录一致
5. **租户上下文**：跨租户读写直接拒绝（RLS 的内存替身）

## 已知简化（升级路径，接口不变）

| 简化 | 生产替代 |
|---|---|
| 内存存储（仅验语义） | `db/migrations` PostgreSQL + RLS（B01 DDL 为准） |
| bagged CART 代理 | LightGBM/XGBoost 多任务 + 生产 conformal（B07 特征工厂） |
| OOD 包络替身 | §5.3 生产 OOD 检测器 |
| 单条实验回写 | DoE 批次 + LIMS/ELN 对接（experiment-svc） |

> **门禁已收口（R3.1，保留项 4/6）**：step4/step8 不再自带「RMSE 漂移 ≤0.5×噪声」
> 简化门禁，统一走 `lifecycle.gates.run_register_gate`（G0–G5，口径 `production-rel`）；
> `model_registry` 行统一由 `ModelLifecycleStore.register` 建立，骨架简化行与生命周期行
> 的双 schema 已消除。G1 可复现性按**本次实际训练行**复现——增量重训的训练集与首轮
> `_split` 不同，沿用 `_split` 会把「数据变了」误判为「不可复现」（实测 8.19% ≥ 1%）。
> **R3.11**：注册行真 DDL 列口径（version/stage/artifact_ref…）+ T0 注册即落工件
> （`save_artifact`，门禁失败不落工件）；训练实现为 TreeEnsemble 生产 surrogate
> （与回放逐位等价），训练产物可被 active_learning `RegistrySurrogate` 加载。
> 仍属替身的部分见 `lifecycle/pipeline.py` docstring（影子观察量、灰度分流）。
