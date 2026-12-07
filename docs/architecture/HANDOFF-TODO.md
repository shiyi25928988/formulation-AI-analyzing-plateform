# 交接 TODO（2026-11-25 · 切换工作电脑）

> 本文件为跨机器交接快照。新环境 clone 本仓库后，以本文档 + `ITERATION_BACKLOG.md` §5（迭代记录）+ `R2-ACCEPTANCE-SUMMARY.md` §6（保留项）为权威进度源，无需其他会话上下文。
> **当前 HEAD**：`4ae5934`（R3.2 交付：代码 `dfcac1c` + 文档同步）。每完成一项，请更新本文档勾选状态并按惯例提交。

## 环境基线（新电脑需重建）

- Python ≥ 3.13，**零第三方依赖**（全部测试只用标准库 `unittest`）
- Git（`.gitattributes` 已统一 LF，Windows 下无需额外配置）
- 可选：Docker（跑 `db/migrations/verify/run_verify.sh` 用；CI 已内嵌 PG 16）

## 测试基线（切换前 120 项；2026-12-07 复跑七套件 153 项全过）

| 套件 | 数量 | 运行方式（注意目录差异） |
|---|---|---|
| lifecycle | 42 | 仓库根：`python -m unittest discover -s lifecycle -q` |
| skeleton | 25 | 仓库根：`python -m unittest discover -s skeleton -q` |
| canary | 16 | **必须在 `canary/` 目录内**：`python -m unittest test_canary -q` |
| features | 13 | 仓库根：`python -m unittest discover -s features -q` |
| replay | 10 | 仓库根：`python -m unittest discover -s tests/replay -q`（若 discover 失败则进目录直跑 `test_replay`） |
| contracts | 18 | **必须在 `packages/contracts/tools/` 目录内**：`python -m unittest test_contracts -q`；校验器：`python tools/validate.py`（同目录） |
| ingest | 29 | 仓库根：`python -m unittest discover -s ingest -q` |

**一键复跑全部**：`python .github/scripts/run_suites.py --expect 153`
（目录差异已固化在脚本里，不必再手工切目录）
**迁移执行验证**：`bash db/migrations/verify/run_verify.sh`（需 Docker 或 `DATABASE_URL`）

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
  必须在自己目录内跑的问题，并带 `--expect 153` 防止测试被静默删减
- `.github/scripts/check_redline.py`：受控文件扫描数据 / 权重 / 密钥扩展名 + 迁移脚本凭据字面量
- 零依赖：Python 3.13 + 标准库，无 pip 安装步骤

### 3. [x] 保留项 4：骨架 step8 改造，接入 lifecycle 正式门禁（已交付，2026-12-07）

- step4/step8 统一走 `lifecycle.gates.run_register_gate`（G0–G5，口径 production-rel）+ `ModelLifecycleStore.register`；骨架自带简化门禁已删除
- `exclude_from_train` 跨代逻辑保持；G1 按本次实际训练行复现（`train_rows` 参数，修复增量重训假失败）
- 回归 153 项全过（skeleton 25）

### 4. [x] 保留项 6：model_registry 双 schema 暂存合并（已交付，2026-12-07）

- 骨架行统一由 `ModelLifecycleStore.register` 建立，字段与生命周期行一致（`model_version / model_stage / gate_report / metrics_json` 等）
- 骨架版本号空间 `SK-xxx`，与生命周期编排 `MV-xxx` 不冲突；`TestRegistrySingleSchema` 断言无 legacy 字段

### 5. [ ] 保留项 5：替身口径清单替换为生产实现（长期项，一期不实现）

五项替身的生产替换路径（仅在验收汇总 §6 维护清单）：①artifact 校验和（现=指标指纹 sha256 → MinIO 字节流哈希）；②影子观察量（重复探测计 prediction_log → 真实请求节拍）；③灰度分流（阶梯替身 → 真实流量分片）；④C2/T2 中位偏差（合成对拍 → 真实双版本在线对拍）；⑤OOD 两级 severe 拒答替身。

### 6. [x] R3 首轮：B05 数据导入 + QC 阻断级规则引擎（已交付，2026-12-07）

- 产出 `ingest/`：声明式规则集 + 三路处置 + `qc_reject` 失败样本库 + QC 报告；规则版本随快照冻结；骨架步骤 1 已接正式引擎（替身收口）
- 29 项验收测试全过；七套件合计 149 项全过；见 `ingest/README.md` 与 `CHANGELOG.md` R3 条目
- 迭代规则：立场稳定（§1 排序 / ADR-01/02/03/12 变更需评审）、先证据后实现、文档与代码同批提交、每轮只解一个主矛盾、数据红线不可协商
- **R3 全程不做**：真实数据接入、多租户 UI、LIMS 对接、知识图谱、生成模型、GNN、私有 LLM

### 7. [ ] 下一轮接续点（R3.3 建议）

- **B10** 数据分级 × 角色权限矩阵细表 + RLS 策略测试：本次 C/D 组断言已把 RLS 与三组角色的
  行为基线固定，可直接作为 B10 的回归底座（`db/migrations/verify/` 扩断言即可）
- **B08** 前端信息架构与页面原型（P1，工程师用不上的短板）
- **B11** 气隙离线包与三层回滚演练脚本；**B13** 剩余部分（import-linter、OpenAPI diff）
- **B12** 白皮书改写（卡客户基线确认）；**B14** 多材料体系配置化扩展验证（卡一期闭环）
- 其后为 B08 前端原型、B10 权限矩阵细表、B11 气隙离线包

## 提交与协作惯例（不可协商）

- 三条一组：代码一条 + 文档同步一条 + 提交号回填一条；一组一推
- 推送前向用户展示改动总览（用户惯例）
- 数据红线：真实配方 / 实测数据 / 模型权重 / 密钥一律不入库（`.gitignore` 与 README「数据红线」）
- 回归不过不算完成；文档不同步不算完成
