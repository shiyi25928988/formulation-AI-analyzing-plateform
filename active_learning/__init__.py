# -*- coding: utf-8 -*-
"""active-learning-svc：信息增益采集 + 下一批实验点推荐（R3.8）。

契约：``openapi/active-learning-svc.json``（两操作：POST /recommend 异步任务、
GET /recommendations/{batch_id}）；发布 ``RecommendationIssued``（目录 publisher
= active-learning-svc）；§17.2 策略有效性由离线回放背书（相对基线轮次下降
≥30% 为门禁——证据在 ``tests/replay``）。

**边界**：不决定实验排程（排程归 experiment-svc）；候选池由约束库在 T0 重建
（§17.2 陷阱三），本服务只消费注入的池读取端口，不从结果反推候选。

**与 prediction / optimization 的语义差异（红线级）**：severe OOD 点在推荐
批次中**披露而非剔除**——契约明文「推荐点必须披露 OOD 等级；severe 点由前端
强制复核确认后才可进 REVIEWED」。拒答数值与剔除点都是 prediction/optimization
的职责，主动学习只负责把不确定的点找出来。
"""
