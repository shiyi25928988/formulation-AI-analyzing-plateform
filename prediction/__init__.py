# -*- coding: utf-8 -*-
"""prediction-svc：配方特征化、多任务推理与契约红线守护（§4.3）。

九服务中第一个**无状态**服务：不写库（审计归 auth-audit-svc）、不发事件
（目录中 prediction-svc 无 publisher 事件）、模型与 OOD 包络在启动时注入。

契约红线（`packages/contracts/openapi/prediction-svc.json`）：

  * 不确定性必返——返回数值时 conformal 三档（0.50/0.70/0.90）齐全，
    未校准档以 ``calibrated=false`` 显式标记；
  * provenance 必返——model_version + feature_set_version +
    dataset_snapshot_id 三元组缺一不可；
  * severe OOD 拒答——该指标不返回 value/intervals/explanation；
  * OOD 检查不可关闭——``ood_check=false`` 仅省略提示，ood_level 仍必返；
  * explain 是可降级项——预算超限降级 deferred，不阻塞推理。

模块结构：featurize（FormulaSpec → 特征向量）/ ood（包络两级处置）/
service（/predict 同步 + /predict/batch 异步 + /tasks 查询 + HTTP）。
"""
