# web —— B08 前端启动：配方工作台 / Pareto 图 / 实验台（页面原型，P1）

让工程师能实际采纳推荐（B08 验收口径）。零框架、零构建、零第三方依赖：
静态 SPA（`app/`，vanilla JS）+ 标准库 HTTP 服务器（`serve.py`，静态托管 +
`/api/{svc}/...` 反代）+ demo 装配器（`demo_stack.py`，一个进程内拉起五条
真实链路）。

## 快速开始

```bash
python web/serve.py                 # demo 栈 + 前端 http://127.0.0.1:9090
python web/serve.py --no-demo       # 仅前端反代（五服务自行另行启动）
# 端口被系统保留/占用时逐个覆盖：
python web/serve.py --experiment-port 18081 --datahub-port 18080 \
    --prediction-port 18082 --optimization-port 18083 --active-learning-port 18084
```

## 页面信息架构（B04 信息架构原型口径）

| 页签 | 内容 | 接入链路 |
|---|---|---|
| 配方工作台 | FS-v1.0 八维配方输入 → 单点预测（三档区间 + provenance + OOD 两级处置 + 解释降级提示） | prediction |
| Pareto 优化 | 1–2 目标 + 预算 → 前沿散点（SVG）+ **剔除三分类披露**（约束/OOD/skew） | optimization（经 prediction） |
| 推荐 · 实验 | 主动学习推荐（UCB/EI/DOE 冷启动）→ **一键采纳为实验** → 九态状态机逐步流转 + 状态日志反查 | active-learning → experiment |
| 数据面 | 合成批次导入（QC 三路处置）/ 快照冻结 / 血缘溯源完整率审计 + 双向 trace | data-hub |

## §16.3 降级提示（页面强制实现）

- **服务不可达**：顶部五服务健康灯（8s 轮询）+ 降级横幅，不可达链路功能停用
- **OOD 两级处置**：advisory 徽标强制提示「仅提示，采纳前须人工复核」；
  severe 拒答渲染为红色拒答卡（绝不显示看似合理的数字）
- **区间宁缺毋假**：`calibrated=false` 档显式标注「未校准（回落/残差）」
- **解释可降级**：`explanation.status=deferred` 显式提示（§15.2 解释是可降级项）
- **整点剔除披露**：Pareto 响应带 `rejected`（约束/OOD/skew）与 `evaluations`
  计数（R3.12 接线时补入 `get_front` 响应——此前剔除计数无处可取）
- **推荐 severe 披露而非剔除**：候选带 `ood_level` 字段（契约明文与
  prediction/optimization 语义相反），前端徽标强制复核

## demo 装配器（demo_stack.py）

**这是演示装配器，不是生产部署**。存储用 `DemoStore`（SkeletonStore +
uuid 主键 + `resolve_master` + 信封形状 emit 的内存替身），五个服务层全部是
生产代码原样运行；世界模型 = tests/replay 合成材料世界。训练侧走 R3.11
口径：TreeEnsemble（生产 surrogate）→ `save_artifact` 落 model_artifact →
注册行真 DDL 列口径 → `assemble_service` 从注册表加载——推荐/优化/预测
消费同一注册版本，训练落工件到推理加载同一条工件链路。

| 服务 | 默认端口 | 装配 |
|---|---|---|
| data-hub | 8080 | `DataHubService(store)`，reader=合成批次（StaticReader） |
| experiment | 8081 | `ExperimentService(store)`，共享同一 store |
| prediction | 8082 | bundle 从注册行构造（conformal 三档 + 包络 OOD；explain=deferred） |
| optimization | 8083 | predictor 进程内直调 prediction（`prediction_response_to_metrics` 适配）+ 邻域变异 proposer |
| active-learning | 8084 | `assemble_service(store, M-v1.0.0, tg_like)` + `doe:DEMO-POOL` 候选池 + 血缘成边 |
| web 前端 | 9090 | 静态 + 反代 |

生产部署：五服务各自 `main()` 启动（真 PostgreSQL / DATABASE_URL），前端
`--no-demo` 反代即可——服务地址经部署配置注入，前端零改动。

## 接线实测发现（本轮修复）

1. **optimization main() 形状错位**：HTTP predictor 把 prediction 契约响应
   （`predictions` 数组）原样返回，`run_pareto` 读 `metrics` 字典 → 全部候选
   误判 severe 剔除。收敛为 `prediction_response_to_metrics` 单一适配函数，
   main() 与 demo 栈共用，测试钉住。
2. **get_front 剔除披露缺失**：`rejected`/`evaluations` 只在 202 task 里，
   前端无处可取 → 补入前沿响应（§16.3）。
3. **端口默认值冲突**：prediction/optimization/active-learning 默认都是
   8082，一起跑必撞——optimization main 默认端口改 8083、prediction-url
   默认改指 8082（原指向 8081 是 experiment-svc，错位）；demo 栈显式指定
   并支持逐端口覆盖。

## 测试

`python -m unittest discover -s web`（CI 十三套件之一）：demo 栈装配、反代
路由 + 静态托管 + 目录穿越拦截、五链路经反代的契约红线（provenance 必返、
区间 calibrated 显式、severe 拒答、剔除披露、九态迁移留痕、血缘成边）、
上游不可达 503 problem。UI 渲染细节不在单测范围（原型以人工验收为准）。
