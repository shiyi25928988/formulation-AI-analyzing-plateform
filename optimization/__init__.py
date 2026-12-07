# -*- coding: utf-8 -*-
"""optimization —— optimization-svc 可运行实现（R3.7，§4.1 / F10）。

多目标 Pareto 优化 + 约束检查。**边界原则**（契约 `x-service-boundary`）：
本服务不直接调模型——推理一律经 prediction-svc（``predictor`` 注入端口，
真实实现为 prediction-svc HTTP 客户端，见替身清单）。契约目录里没有
optimization-svc 的 publisher 事件，故本服务不发事件（不像 datahub /
experiment）；任务态为进程内替身，真实实现应入 batch 队列表。

无迁移、无 RLS 写入——与 prediction 同为「红线压在响应结构上」的形态，
外加任务态异步语义（task.schema 状态机 queued → running → succeeded）。
"""
