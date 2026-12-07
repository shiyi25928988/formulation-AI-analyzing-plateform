# -*- coding: utf-8 -*-
"""experiment-svc：实验状态机、结果回写与九态迁移（§4.1 / §6.1）。

沿 data-hub-svc（R3.3）验证过的「契约 → 可运行」切片路径：

  * 共享存储适配层（``datahub.pg_store.PostgresStore`` + ``mapping``）——
    两服务共享主数据与事件流，表注册表统一维护；
  * 迁移白名单镜像 001 DDL 触发器（``machine``，机械绑定）；
  * 事件只发 ``ExperimentCompleted``（契约目录注册的 publisher 就是
    experiment-svc；DataAccepted/DataRejected 的 publisher 是 data-hub-svc，
    质量判定事件归 QC 侧，本服务不越界）；
  * 状态日志落 004 新增的 ``experiment_state_log``（追加写）。

模块结构：machine（白名单）/ service（三操作 + HTTP）/ test_experiment。
"""
