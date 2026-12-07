# -*- coding: utf-8 -*-
"""Pareto 非支配排序：多目标优化的纯函数核心。

约定：目标值越大越好（maximize）或越小越好（minimize）按 objectives 的
direction 归一为「越高越好」的效用值后再比较，排序逻辑不感知方向。

**severe OOD 不进前沿**：被拒答的指标没有 value（prediction-svc 契约红线），
缺目标值的点无法参与支配比较——由 service 层在评估后整点剔除，本模块的
输入保证每点目标值齐全。
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

Objective = dict            # {"metric": str, "direction": "maximize"|"minimize"}
Scored = dict               # {"candidate_id", "formula", "scores": {metric: value}, ...}


def utility(value: float, objective: Objective) -> float:
    """把目标原始值归一为「越大越好」的效用值。"""
    if objective["direction"] == "minimize":
        return -value
    return value


def dominates(a: Scored, b: Scored, objectives: Sequence[Objective]) -> bool:
    """a 支配 b：所有目标 a 不劣于 b，且至少一个严格更优。

    相等值不算严格更优；两两全等的点互不支配（都留在前沿）。
    """
    strictly_better = False
    for obj in objectives:
        ua = utility(a["scores"][obj["metric"]], obj)
        ub = utility(b["scores"][obj["metric"]], obj)
        if ua < ub:
            return False
        if ua > ub:
            strictly_better = True
    return strictly_better


def nondominated_sort(points: Iterable[Scored],
                      objectives: Sequence[Objective]) -> list[Scored]:
    """返回第一层非支配前沿（保持输入顺序）。O(n²)——一期预算 ≤ 数百点，
    不引入 NSGA-II 的分层拥挤度 machinery（生成式优化属三期，ADR-12）。"""
    pts = list(points)
    front: list[Scored] = []
    for i, p in enumerate(pts):
        dominated = False
        for j, q in enumerate(pts):
            if i == j:
                continue
            if dominates(q, p, objectives):
                dominated = True
                break
        if not dominated:
            front.append(p)
    return front


def target_hits(point: Scored, objectives: Sequence[Objective]) -> int:
    """达成验收阈值（target_min）的目标数——仅用于前沿内排序，不进响应
    （契约 objectives item additionalProperties=false）。"""
    hits = 0
    for obj in objectives:
        tmin = obj.get("target_min")
        if tmin is None:
            continue
        v = point["scores"].get(obj["metric"])
        if v is None:
            continue
        if (obj["direction"] == "maximize" and v >= tmin) or \
           (obj["direction"] == "minimize" and v <= tmin):
            hits += 1
    return hits


def rank_front(front: list[Scored],
               objectives: Sequence[Objective]) -> list[Scored]:
    """前沿内稳定排序：达标数降序 → 首目标效用降序 → candidate_id 字典序。"""
    def key(p: Scored) -> tuple:
        first = objectives[0] if objectives else None
        u0 = utility(p["scores"][first["metric"]], first) if first else 0.0
        return (-target_hits(p, objectives), -u0,
                str(p.get("candidate_id", "")))
    return sorted(front, key=key)


def evaluate_budget_cap(budget: dict | None, *,
                        default_evaluations: int = 1000,
                        default_runtime_s: int = 600) -> dict:
    """归一 search_budget：契约可选字段，缺省给保守默认；非法值抛 ValueError。"""
    budget = budget or {}
    cap = {
        "max_evaluations": budget.get("max_evaluations", default_evaluations),
        "max_runtime_s": budget.get("max_runtime_s", default_runtime_s),
    }
    if not isinstance(cap["max_evaluations"], int) or cap["max_evaluations"] < 100:
        raise ValueError("search_budget.max_evaluations 需为 ≥100 的整数")
    if not isinstance(cap["max_runtime_s"], int) or cap["max_runtime_s"] < 60:
        raise ValueError("search_budget.max_runtime_s 需为 ≥60 的整数")
    return cap
