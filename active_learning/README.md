# active-learning-svc（R3.8 服务层 + R3.9 HTTP 层与事件总线）

信息增益采集 + 下一批实验点推荐（§4.1）。契约：`packages/contracts/openapi/active-learning-svc.json`
（两操作：`POST /recommend` 异步任务、`GET /recommendations/{batch_id}`）；
发布 `RecommendationIssued`（目录 publisher = active-learning-svc）；
策略有效性由离线回放背书（§17.2：相对基线轮次下降 ≥30% 为门禁，证据在 `tests/replay`）。

**R3.9 已接线**：HTTP 层（`POST /recommend` + `GET /recommendations/{batch_id}`
+ `/healthz`，RFC 9457，幂等重放走 `Idempotency-Replay` 响应头）与事件总线
适配 `pg_event_sink`（emit → `domain_event` §16.4 信封 + 审计哈希链 → 同事务
喂血缘 `LineageWriter.consume`，推荐批次自动成 `recommended_by` 边）。37 项测试。

## 红线（逐条由测试钉死）

| 红线 | 落点 |
|---|---|
| 推荐响应必返 provenance 三元组（缺一即违约） | `bundle` 构造注入，`provenance` 由 `ModelBundle` 结构性生成 |
| **severe OOD 披露而非剔除/拒答** | 与 prediction（拒答数值）/optimization（整点剔除）相反：契约明文「推荐点必须披露 OOD 等级；severe 点由前端强制复核确认后才可进 REVIEWED」；空包络 → 全 severe 诚实披露 |
| `RecommendationIssued` 过运行时契约门禁 | `emit` 先 `datahub.events.validate_payload` + publisher 交叉检查（越界/坏 payload 抛 `ContractViolation`，发出即违约宁可抛错） |
| 未校准模型不得返回 interval 结构 | `intervals` 一律不返（schema 可选；surrogate 端口无 conformal 校准，宁缺毋假；待接 prediction-svc 校准输出后再返） |
| 特征集 skew 即拒（ADR-04） | 请求 `feature_set_version` ≠ `bundle.feature_set_version` → 拒绝推荐 |
| 候选池纪律（§17.2 陷阱三） | `pool_reader` 注入端口；池由约束库在 T0 重建，服务只消费、不从结果反推 |
| batch_size ∈ [1, 24]、策略枚举、M-vX.Y.Z | `_validate_body` 全量校验，未知字段/缺失即拒 |
| 不决定实验排程 | 边界声明；推荐批次只产候选点，排程归 experiment-svc |

## 采集函数（`acquisition.py`）

| 策略 | 实现 | 出处 |
|---|---|---|
| `active_ucb` | 利用（点估计归一）+ 外推感知探索（novelty，β=0.8），§17.2 已验证口径自 `tests/replay/strategies.UncertaintySamplingStrategy` 移植 | 不用 bagged std 做探索项的教训（R2 保留项 1）随实现固化 |
| `active_ei` | 最大化 EI（target_min 下界口径）：`(μ-t)·Φ(z)+σ·φ(z)`，σ=0 退化 `max(μ-t,0)` | 目标方向恒为「越大越好」（契约只有下界无方向开关） |
| `doe_latin` | 逐维 k 层贪心 + 格占用平局裁决（无裁决会漏层，实测修正） | 冷启动（无训练数据） |
| `doe_full_fractional` | maximin 空间填充贪心 | 冷启动 |

去冗余（§4.1）：`select_diverse` 按增益降序贪心，与已选点归一化距离 <
`min_distance` 的点跳过。冷启动策略不需要 surrogate；active_* 无 surrogate
即 `ConfigurationError`，绝不静默退化为随机。

## 模块结构

| 文件 | 职责 |
|---|---|
| `acquisition.py` | 四策略 + 去冗余（纯函数，无 I/O） |
| `service.py` | 端口注入 + 两操作 + 任务态 + 幂等 + 事件汇；R3.9 追加 `pg_event_sink`（事件总线）+ HTTP 层（Handler / make_server / main，端口 8082） |
| `test_active_learning.py` | 37 项：采集函数 / 校验 / 端口缺失拒绝 / 契约门禁 / 幂等 / 事件总线 / HTTP 契约层 |

## 端口（边界原则机械化）

| 端口 | 签名 | 缺失时 |
|---|---|---|
| `bundle` | `prediction.service.ModelBundle` | 必配（provenance 来源） |
| `surrogate` | `predict(x)→float` / `predict_std(x)→float`（对齐 `tests/replay/surrogate.BaggedEnsemble`，LightGBM 适配器接口不变） | active_* 拒绝构造；doe_* 可缺 |
| `pool_reader` | `ref → [{candidate_id, x, formula}]` | 任务 failed（retryable） |
| `ood` | `EnvelopeOOD.level(x)`（复用 prediction.ood） | 默认空包络 → 全 severe |
| `emit` | `(event_type, payload)` 事件汇 | 默认进程内收集；`pg_event_sink(store)` 接 `domain_event`（内含 publisher + payload 双门禁），`consumers` 同事务喂血缘成边 |

## 替身清单（接真依赖时逐项替换）

- ~~`emit` 事件汇~~ **R3.9 已接**：`pg_event_sink` 落 `domain_event`；剩余替身见下
- `surrogate`：回放代理模型（bagged 树）可直插；生产 LightGBM 适配器接口已对齐；`main()` 未装配——active_* 请求运行期以 ConfigurationError 拒绝（诚实失败不静默）
- `pool_reader`：data-hub 候选集落表后的查询端口待接（当前测试用内存池；`main()` 未装配——任务 failed + retryable）
- 幂等：进程内 `_idem`，跨实例共享待接
- 推荐批次落表：契约无对应表（001 无 `recommendation` 表），批次存进程内；落表属后续迁移
- 事件投递：当前「落库后同事务同步消费」（沿 experiment 惯例）；真正的解耦投递（outbox 轮询）待接
