# B05 · 数据导入 + QC 阻断级规则引擎

§3.3 化工领域约束 / §6.1 九态状态机 / §7.1 质量规则引擎的可运行实现（零第三方依赖）。
**全部数据与规则均为合成口径，符合 §17.3 数据红线。**

## 模块与职责

| 文件 | 职责 |
|---|---|
| `rules.py` | 声明式规则 `rule_id / level / expression / scope / message / params`；内置谓词白名单（无 eval）；规则集版本 = 内容 sha256 |
| `qc.py` | 逐行判定、`Finding / RowQC / QCReport`（行号 + 规则 ID + 规则版本）；严重度 blocking > warning > hint > pass |
| `units.py` | 导热系数 / 体积电阻率 / 粘度 / Tg / 剪切强度归一到基准单位，保留原始值与原始单位 |
| `importer.py` | 导入编排：三路处置 + 失败样本库 + 人工复核队列 + `FormulaImported` 事件（契约 payload） |
| `test_ingest.py` | 29 项验收测试 |

## 三路处置（红线：阻断级不静默放行）

| 判定 | 处置 | 落点 |
|---|---|---|
| `blocking` | 拒收，**不进主数据/训练集** | `qc_reject` 失败样本库：原始行、行号、规则 ID、规则集版本均留存；负结果一等数据，修正后重导入以新批次追加，原记录不删改 |
| `warning` | 放行但打 `qc_flag=warn` | 训练时降权或排除（§3.3）；QC 报告留痕 |
| `hint` / `pass` | 放行 | `hint` 另进 `qc_review_queue` 人工复核队列 |

规则集可按项目 / 材料体系启用（`scope=("project", id)` / `("material_system", name)`），
`RuleSet.override()` 生成新版本；骨架快照 `dataset_snapshot.qc_rule_set_version` 冻结当时版本，
训练可复现。事件 `FormulaImported` payload 严格对齐 B04 契约（`import_batch_id / row_count / blocked_count`）。

**R3.3 补录**：导入行的阻断明细发 `ImportRowRejected`（`import_batch_id / line_no / reason_codes / rule_set_version / qc_reject_id`）——此前 `FormulaImported` 只有聚合 `blocked_count`，明细无事件可发；`DataRejected` 是 `experiment_id` 维度的**实验** QC 拒收，两者不可互换。明细存失败样本库 `qc_reject`（003 DDL，追加写）。

**行键与 DDL 列名对齐**：写 `qc_reject` / `qc_review_queue` 用 `import_batch_id`（003 DDL 列名），不是 `batch_id`——行内的 `row["batch_id"]` 是**材料批次**，另一概念。

**规则集版本与顺序无关**：指纹按 `rule_id` 排序后计算（落表后数据库返回行序不保证，原实现会让同一份规则集重载算出不同版本，「规则版本随快照冻结」失效）。`rules` 元组顺序只影响QC 报告的呈现次序（默认集按 R 阻断 → W 告警 → H 提示排列）。

## 运行

```bash
python -m unittest discover -s ingest -q            # 29 项
python -m unittest discover -s skeleton -q          # 骨架 21 项（步骤 1 已接本引擎）
```

骨架 `SkeletonPipeline(..., rule_set=自定义规则集)` 可注入规则集；默认 `DEFAULT_RULE_SET` 为 §3.3 三级口径。

## 生产替换路径（接口不变）

1. 内存 `qc_reject` / `qc_review_queue` → 生产表 + MinIO 原始行引用（`qc_report_ref`）
2. 内容寻址规则版本 → `quality_rule` 表行 + `dataset_snapshot.scope_json` 冻结
3. 合成谓词参数（活化窗口 / 3σ 基线）→ 项目基线与材料体系配置
4. 单位归一表 → 扩展至全指标字典（保留 raw_value/raw_unit 审计双留）

骨架九态状态机的 `QC_PENDING → ACCEPTED / REJECTED` 与三路处置语义一致：
导入前阻断进失败样本库，回写后阻断走 `REJECTED`，两条路径均不回退、不删除。
