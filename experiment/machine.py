# -*- coding: utf-8 -*-
"""实验九态状态机（§6.1）：迁移白名单单一来源。

**机械绑定**：``EXPERIMENT_TRANSITIONS`` 必须逐字镜像
``db/migrations/001_init_schema.sql`` 的 ``experiment_transition_guard``
白名单——``test_experiment.py`` 用正则从 SQL 反解白名单做相等断言
（与 lifecycle/test_lifecycle 对 002 的镜像断言同构）。改动任何一侧必须
同批同步另一侧。

边界（§4.1）：experiment-svc 只负责状态迁移与结果回写，**不做质量判定**
——QC_PENDING 之后的 ACCEPTED/REJECTED 由质量判定方（data-hub-svc 规则
引擎）驱动，本模块只校验迁移合法性并落状态日志。
"""
from __future__ import annotations

STATES = frozenset({
    "RECOMMENDED", "REVIEWED", "SCHEDULED", "IN_PROGRESS", "COMPLETED",
    "QC_PENDING", "ACCEPTED", "REJECTED", "CANCELLED",
})

INITIAL_STATE = "RECOMMENDED"

#: 合法迁移白名单（镜像 001 experiment_transition_guard）
EXPERIMENT_TRANSITIONS = frozenset({
    ("RECOMMENDED", "REVIEWED"),
    ("RECOMMENDED", "CANCELLED"),
    ("REVIEWED", "SCHEDULED"),
    ("REVIEWED", "CANCELLED"),
    ("SCHEDULED", "IN_PROGRESS"),
    ("SCHEDULED", "CANCELLED"),
    ("IN_PROGRESS", "COMPLETED"),
    ("IN_PROGRESS", "CANCELLED"),
    ("COMPLETED", "QC_PENDING"),
    ("COMPLETED", "CANCELLED"),
    ("QC_PENDING", "ACCEPTED"),
    ("QC_PENDING", "REJECTED"),
})

#: 迁移必须携带 reason 的目标态（负结果一等数据，§3.3）
REASON_REQUIRED = frozenset({"REJECTED", "CANCELLED"})


class IllegalTransition(ValueError):
    """不在白名单内的迁移——HTTP 层映射为 409 invalid-transition。"""


def check_transition(from_state: str, to_state: str) -> None:
    """校验一次迁移；非法即抛 IllegalTransition。

    终态（ACCEPTED / REJECTED / CANCELLED）不可迁出——白名单里没有任何
    以它们为 from_state 的条目，同一张表天然表达，无需额外判断。
    """
    if from_state not in STATES or to_state not in STATES:
        raise IllegalTransition(
            f"未知状态：from={from_state!r} to={to_state!r}"
            f"（合法集合：{sorted(STATES)}）")
    if (from_state, to_state) not in EXPERIMENT_TRANSITIONS:
        raise IllegalTransition(
            f"非法实验迁移 {from_state} -> {to_state}"
            f"（白名单镜像 001 experiment_transition_guard）")
