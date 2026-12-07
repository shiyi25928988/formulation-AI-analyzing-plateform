# prediction-svc 可运行实现（R3.5）

九服务中第一个**无状态**服务：不写库（审计归 auth-audit-svc）、不发事件
（目录中 prediction-svc 无 publisher 事件）、无需迁移——模型与 OOD 包络在
启动时注入，对齐 `packages/contracts/openapi/prediction-svc.json`。

## 范围与边界

| 操作 | 路径 | 语义 |
|---|---|---|
| `predictSingle` | `POST /predict` | 单配方实时预测（同步，< 2s P95） |
| `predictBatch` | `POST /predict/batch` | 批量虚拟筛选（异步替身：同步执行后返回 succeeded 任务） |
| `getTask` | `GET /tasks/{task_id}` | 批量任务状态查询 |

**不做**：优化（optimization-svc）、写库（audit 归 auth-audit-svc）、
质量判定（data-hub-svc）。

## 契约红线的机械化落实

| 红线 | 落实方式 | 测试 |
|---|---|---|
| provenance 三元组必返 | 每个响应带 `model_version` / `feature_set_version` / `dataset_snapshot_id` / `served_at` / `registry_id`，pattern 契约正则断言 | `test_response_shape_and_provenance_patterns` |
| 不确定性必返 | 返回数值时三档（0.50/0.70/0.90）齐全；未校准档 `calibrated=false` 显式标记（关校准与档位样本不足均不省略结构） | `test_intervals_*` / `test_calibrate_false_*` |
| severe OOD 拒答 | value/intervals/explanation **整体缺省**（不是 null，是键不出现） | `test_severe_refuses_to_return_numbers` |
| advisory 强制降级提示 | `advisory_only: true`（语义校验 `semantic_check_prediction` 逐条断言） | `test_advisory_forced_advisory_only` |
| OOD 不可关闭 | `ood_check=false` 仅省略提示语义，`ood_level` 仍计算仍返回 | `test_ood_check_false_still_returns_ood_level` |
| explain 可降级 | 预算不可用 → `{"status": "deferred", "top_factors": []}`，不阻塞推理 | `test_explain_deferred_when_unavailable` |
| training-serving skew | 装配时模型特征集版本 ≠ 工厂版本即拒绝启动（ADR-04） | `test_feature_version_mismatch_rejected_at_startup` |
| 错误不带预测结果 | 500/400 一律 RFC 9457，响应体无 `predictions` 键 | `test_error_response_carries_no_predictions` |

幂等：重放标记走响应头 `Idempotency-Replay: true`——`PredictResponse` 是
additionalProperties=false，不能像 data-hub 那样往体里塞标记字段（契约
结构不同，处置不同）。

## 模块结构

| 文件 | 职责 |
|---|---|
| `featurize.py` | 契约 `FormulaSpec` → FS-v1.0 八维原始向量：按 role 铺开（resin→当量配比、curing_agent/filler/dispersant→phr），工艺换算（min→h、post_cure 布尔→150.0/0.0、rh 缺省 50）。缺角色记 0，未知 role 忽略 |
| `ood.py` | 包络两级处置（与骨架 `_ood_level` 同一判据，抽为可注入组件）：出包络 1 维 advisory、≥2 处（含 10% 外扩外）severe。未装配包络一律 severe——宁可全拒 |
| `service.py` | `ModelBundle`/`MetricModel`（模型工件 + 三档校准半宽）/ `PredictionService` / 标准库 HTTP |
| `test_prediction.py` | 44 项测试：特征化、OOD、契约红线组、批量任务、HTTP 层 |

## 校准降级口径

三档半宽来自模型工件的 `calib`（对应 §5.2 / F1 `calib_stat` 物化口径）：

* 档位有半宽且 `calibrate=true` → `calibrated: true`；
* 档位样本不足（`calib[档]=None`）→ 回落最宽已校准档 × 1.5，`calibrated: false`；
* `calibrate=false`（调用方显式关闭）→ 结构仍必返，全部 `calibrated: false`；
* 无任何已校准档 → 回落 `residual_std`。

## 替身清单（一期不做，接口不变）

* 模型工件加载：生产从 `model_registry` + MinIO 拉取；当前构造函数注入
  （`main()` 空包络启动 → 全部 severe 拒答，宁拒不猜）；
* OOD 检测器：训练包络替身 → §5.3 生产检测器（`level(x)` 接口不变）；
* 解释器：线性贡献替身（`contributions(x)`）→ shap-group；
* `candidate_set_ref`：本地 JSON 文件（MinIO 待接）；批量任务同步执行
  （应入 batch 队列），结果驻进程内存（`result_ref: mem://...`）。

## 与 data-hub / experiment 的切片对照

R3.3（datahub）→ R3.4（experiment）验证「契约 → 可运行」并暴露存储缺口；
R3.5（prediction）验证的是**无状态推理服务的契约红线**——没有迁移、没有
事件、没有 RLS，红线的落实全部压在响应结构上，因此测试的重心从「落表
正确」转向「响应逐字段符合契约 + 语义条件校验」。三个服务合计覆盖了
契约形态的三大类：有状态写库、状态机编排、无状态推理。

启动：`python -m prediction.service`（端口 8082；生产需先注入真实 ModelBundle）。
