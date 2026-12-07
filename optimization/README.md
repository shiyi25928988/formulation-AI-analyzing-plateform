# optimization —— optimization-svc 可运行实现（R3.7）

多目标 Pareto 优化 + 约束检查（§4.1 / F10）。与 `prediction/` 同为「无迁移、
无事件、无 RLS 写入」的形态；差别是契约任务态（异步语义），本切片同步执行
后返回终态任务视图。

## 边界原则（契约 `x-service-boundary`，不可妥协）

**不直接调模型——推理一律经 prediction-svc。** `ParetoService(predictor)`
的 `predictor` 是注入端口：签名 `formula → {"metrics": {metric: {value,
ood_level, intervals}}, "provenance": {...}}`，语义对齐 prediction-svc 的
`/predict` 响应；`main()` 入口内置了 prediction-svc HTTP 客户端作为默认
装配。**predictor 缺失即拒绝构造**（宁可不起服务，不返回看似合理的数字）。

候选提议 `proposer(budget) → list[FormulaSpec]` 同为注入端口：默认实现须由
调用方提供种子配方集（邻域变异），候选池来自 data-hub 历史配方版本 + MinIO，
待接（替身清单）。

## 模块

| 文件 | 职责 |
|---|---|
| `pareto.py` | 纯函数核心：`dominates` / `nondominated_sort`（O(n²) 第一层前沿——一期预算 ≤ 数百点，不引入 NSGA-II 的分层拥挤度，生成式优化属三期 ADR-12）/ `rank_front`（达标数 → 首目标 → id）/ `evaluate_budget_cap`（search_budget 归一与校验） |
| `service.py` | `ConstraintChecker`（§3.3 约束 = 质量规则 + 工艺边界，复用 ingest QC 引擎单一来源）+ `ParetoService`（三操作 + 任务态 + 幂等）+ 标准库 HTTP |
| `test_optimization.py` | 36 项：纯函数 / 约束检查 / 任务红线 / 幂等 / HTTP |

## 契约红线（每条有测试钉住）

| 红线 | 落实 |
|---|---|
| 不直接调模型 | predictor 构造注入，缺失即 `ConfigurationError` |
| severe OOD 不进前沿 | 被拒答指标无 value，无法参与支配比较——整点剔除并计数 |
| training-serving skew（ADR-04） | 评估返回的 `feature_set_version` 与请求不一致 → 整点剔除；全点剔除 → 任务 `failed`（`failure.reason` 无敏感数据，`retryable`） |
| 前沿 provenance 必返且互一致 | 混版本点整点剔除；响应 `provenance` 为单对象三元组 |
| 响应 `additionalProperties=false` | points / objectives / task 均按契约字段集，剔除/预算统计不塞响应体 |
| 请求体未知字段 400 | 对齐契约 additionalProperties=false，不静默吞 |
| 预算防高维退化（§5.3） | `max_evaluations` 严格计数（约束过滤不占推理预算）；预算非法即 400 |

## 约束检查口径

`/constraints/check` 复用 `ingest.qc.evaluate_row`（与 data-hub 导入侧同一
规则引擎、同一规则集版本指纹）：FormulaSpec 先经 `prediction.featurize.
formula_to_x` 特征化为 FS-v1.0 行向量再判定。**`hint` 不进响应**——契约
severity 枚举只有 blocking/warning 两档，hint 语义更弱且不可映射（映射会
虚增告警）。`passed = 无 blocking 违规`。

实测口径（写测试前验证过）：合法配方对 `DEFAULT_RULE_SET` 判 `hint` 级
（仅 H-01 命名），无 blocking；工艺温度规则 R-05 只有**下限**（120°C），
规则库无上限规则——「工艺边界」的完整化属规则库扩展，不在本切片。

## 运行

```bash
# 单元测试（零依赖）
python -m unittest discover -s optimization -q

# 起服务（推理经 prediction-svc）
python -m optimization.service --prediction-url http://127.0.0.1:8082 --port 8083
```

## 替身清单（一期不做，接口不变）

- 任务态与前沿存进程内 dict——真实实现应入 batch 队列表（§15.2 四队列隔离）
- 任务同步执行：受理即完成返回终态（契约语义为分钟级迭代搜索的异步任务）
- `max_runtime_s` 预算暂不强制（同步执行无挂起点），`max_evaluations` 严格计数
- `proposer` 候选池待接 data-hub 历史配方版本 + MinIO
- predictor 默认 HTTP 客户端未做重试/熔断（§16.3 降级策略待接）
