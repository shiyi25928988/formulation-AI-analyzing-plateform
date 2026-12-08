# active-learning-svc（R3.8 服务层 + R3.9 HTTP/事件总线 + R3.10 surrogate/pool 接真）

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
| `service.py` | 端口注入 + 两操作 + 任务态 + 幂等 + 事件汇；R3.9 追加 `pg_event_sink`（事件总线）+ HTTP 层；R3.10 追加 `assemble_service`（真库装配，main 与单测共用） |
| `surrogate.py` | **R3.10 接真**：`TreeEnsemble`（与回放代理逐位等价 + 工件 JSON 往返）/ `save_artifact` / `load_artifact`（checksum 复算）/ `RegistrySurrogate`（真 DDL 口径 + stage 守卫）/ `DbPoolReader`（`doe:{code}` → doe_design） |
| `test_active_learning.py` | 53 项：采集 / 校验 / 端口拒绝 / 契约门禁 / 幂等 / 事件总线 / HTTP 契约层 / 工件往返 / 注册表守卫 / 装配端到端 |

## 端口（边界原则机械化）

| 端口 | 签名 | 缺失时 |
|---|---|---|
| `bundle` | `prediction.service.ModelBundle` | 必配（provenance 来源） |
| `surrogate` | `predict(x)→float` / `predict_std(x)→float`（对齐 `tests/replay/surrogate.BaggedEnsemble`，LightGBM 适配器接口不变） | active_* 拒绝构造；doe_* 可缺 |
| `pool_reader` | `ref → [{candidate_id, x, formula}]` | 任务 failed（retryable） |
| `ood` | `EnvelopeOOD.level(x)`（复用 prediction.ood） | 默认空包络 → 全 severe |
| `emit` | `(event_type, payload)` 事件汇 | 默认进程内收集；`pg_event_sink(store)` 接 `domain_event`（内含 publisher + payload 双门禁），`consumers` 同事务喂血缘成边 |

## R3.10 接真（surrogate / pool_reader）

**migration 005 `model_artifact`**：append-only 工件存储（payload 树集成 JSON +
checksum 复算；`UNIQUE(tenant_id, model_version)`；显式 REVOKE 默认权限）。
`model_registry.artifact_ref` 以 `db://model_artifact/<version>` 指向本表；
MinIO 接通后替换 `RegistrySurrogate` 的 ref 解析层，接口不变。

| 组件 | 说明 |
|---|---|
| `TreeEnsemble` | 与回放 `BaggedEnsemble` 同算法（同 seed 逐位一致，等价测试钉住）；`to_artifact` / `from_artifact` JSON 往返 |
| `save_artifact` / `load_artifact` | 落表 + checksum 复算（不匹配拒载）；同版本重发拒绝 |
| `RegistrySurrogate` | 读真 DDL 口径 `model_registry`（version/stage/artifact_ref）→ 工件 → 单指标 surrogate（predict/predict_std/X_fit）；stage ∈ {registered,shadow,canary,production} 可载，deprecated 拒绝；非 `db://` ref 拒绝（MinIO 待接）；指标缺失拒绝 |
| `DbPoolReader` | `doe:{code}` → `doe_design.params_json.candidates`（约束库 T0 重建落表的读取端；形状校验）；写入端已由 R3.14 `datahub.constraint_pool.ConstraintPoolWriter` 接真，读写同字段口径 |
| `assemble_service` | main 与单测共用的真库装配：bundle 从 registry 行构造（feature_set_version 经 `feature_set` 表解析，缺失拒绝——provenance 不容猜测）；`metrics_allowed` 装配指标绑定（单指标 surrogate，越界指标 400——防 provenance 混淆） |

**训练侧落工件**：~~`save_artifact` API 就绪，skeleton/lifecycle 注册链路接线属
训练侧接真~~ **R3.11 已接**——skeleton/lifecycle T0 注册即落工件，注册行真 DDL
列口径（version/stage/artifact_ref），`RegistrySurrogate` 可直接加载生命周期
注册的模型（等价闭环测试钉住）。

## 替身清单（接真依赖时逐项替换）

- ~~`emit` 事件汇~~ **R3.9 已接**：`pg_event_sink` 落 `domain_event`
- ~~`surrogate` / `pool_reader`~~ **R3.10 已接**：`RegistrySurrogate` / `DbPoolReader`
- ~~推荐批次落表~~ **R3.13 已接**：`batch_writer` 端口 + `pg_batch_writer`
  落 recommendation 行（001 + 006 batch_code；先持久化后广播；采纳回写归
  experiment-svc）
- 剩余替身：MinIO 工件外移（现 `db://` 落 model_artifact 表）；幂等跨实例
  共享；事件投递 outbox 化（批次落表已按「先持久化后广播」走半程；现 emit
  落库后同事务同步消费）
