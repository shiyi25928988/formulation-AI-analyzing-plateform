# -*- coding: utf-8 -*-
"""采集函数与批次去冗余（§4.1 / §17.2）。

四个策略，全部只做「从给定池里挑点」：

* ``score_ucb``        —— active_ucb：利用（点估计归一）+ 外推感知探索
  （到最近已标注点的距离）。**§17.2 已验证口径**，从 ``tests/replay/
  strategies.UncertaintySamplingStrategy`` 移植；不用 bagged std 做探索项
  的教训（R2 验收保留项 1）随实现一并固化：bagging 共识使无数据区 std
  反而更低，novelty 距离才指向零覆盖区。
* ``score_ei``         —— active_ei：最大化 EI（target_min 下界口径）。
* ``latin_indices``    —— doe_latin：冷启动（无训练数据），逐维分层覆盖。
* ``maximin_indices``  —— doe_full_fractional：冷启动，批内最大化最小距离
  （空间填充）。

去冗余（§4.1）：``select_diverse`` 按增益降序贪心选点，与已选点归一化距离
< min_distance 的点跳过——批次内最小特征距离约束。

冷启动口径：doe_* 不需要 surrogate；active_* 无 surrogate 即拒绝构造
（``ConfigurationError``），绝不静默退化为随机。
"""
from __future__ import annotations

import math

STRATEGIES = ("active_ucb", "active_ei", "doe_latin", "doe_full_fractional")
DOE_STRATEGIES = ("doe_latin", "doe_full_fractional")
BETA_UCB = 0.8          # §17.2 实测口径：探索项以全池均值定标


class ConfigurationError(ValueError):
    """端口缺失或装配不一致——宁可拒绝构造，不带病运行。"""


def _bounds(points: list[list[float]]) -> tuple[list[float], list[float]]:
    lo = [min(col) for col in zip(*points)]
    hi = [max(col) for col in zip(*points)]
    return lo, hi


def _normalize(x: list[float], lo: list[float],
               span: list[float]) -> list[float]:
    return [(v - s) / t for v, s, t in zip(x, lo, span)]


def _dist(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((p - q) ** 2 for p, q in zip(a, b)))


def novelty(x_norm: list[float], labeled_norm: list[list[float]]) -> float:
    """到最近已标注点的 L2 距离；无标注点时返回 1（满探索）。"""
    best = min((_dist(x_norm, lx) for lx in labeled_norm), default=1.0)
    return best


def score_ucb(pool_xs: list[list[float]],
              preds: list[float],
              labeled: list[list[float]],
              beta: float = BETA_UCB) -> list[float]:
    """active_ucb 采集值（§17.2 口径：利用归一 + novelty 均值定标）。"""
    if not pool_xs:
        return []
    all_pts = pool_xs + [list(x) for x in labeled]
    lo, hi = _bounds(all_pts)
    span = [(h - s) or 1.0 for s, h in zip(lo, hi)]
    p_lo, p_hi = min(preds), max(preds)
    p_rng = (p_hi - p_lo) or 1.0
    labeled_n = [_normalize(list(x), lo, span) for x in labeled]
    novs = [novelty(_normalize(x, lo, span), labeled_n) for x in pool_xs]
    n_mean = (sum(novs) / len(novs)) or 1.0
    return [(p - p_lo) / p_rng + beta * (nv / n_mean)
            for p, nv in zip(preds, novs)]


def score_ei(preds: list[float], stds: list[float],
             target_min: float) -> list[float]:
    """最大化 EI（改进基准 = objective.target_min 下界）。

    EI(μ,σ) = (μ - target)·Φ(z) + σ·φ(z)，z = (μ - target)/σ；
    σ=0 退化为 max(μ - target, 0)。目标方向恒为「越大越好」
    （契约只有 target_min 下界，无 maximize/minimize 开关）。
    """
    def _phi(z: float) -> float:          # 标准正态密度
        return math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)

    def _Phi(z: float) -> float:          # 标准正态 CDF（erf 精度足够）
        return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))

    gains: list[float] = []
    for mu, sd in zip(preds, stds):
        sd = max(float(sd), 1e-12)
        z = (mu - target_min) / sd
        gains.append(max(0.0, (mu - target_min) * _Phi(z)
                         + sd * _phi(z)))
    return gains


def _cold_gains(pool_xs: list[list[float]]) -> list[float]:
    """冷启动采集值 = novelty（到池内其余点的平均距离），空间填充导向。"""
    lo, hi = _bounds(pool_xs)
    span = [(h - s) or 1.0 for s, h in zip(lo, hi)]
    pts = [_normalize(x, lo, span) for x in pool_xs]
    out = []
    for i, p in enumerate(pts):
        others = [q for j, q in enumerate(pts) if j != i]
        out.append(novelty(p, others) if others else 1.0)
    return out


def select_diverse(gains: list[float], pool_xs: list[list[float]], k: int,
                   min_distance: float) -> list[int]:
    """按增益降序贪心选 k 个；min_distance > 0 时跳过批内近邻（归一空间）。"""
    if not pool_xs:
        return []
    lo, hi = _bounds(pool_xs)
    span = [(h - s) or 1.0 for s, h in zip(lo, hi)]
    pts = [_normalize(x, lo, span) for x in pool_xs]
    order = sorted(range(len(gains)), key=lambda i: gains[i], reverse=True)
    picked: list[int] = []
    for i in order:
        if len(picked) >= k:
            break
        if min_distance > 0 and any(
                _dist(pts[i], pts[j]) < min_distance for j in picked):
            continue
        picked.append(i)
    return picked


def latin_indices(pool_xs: list[list[float]], k: int) -> list[int]:
    """doe_latin：逐维把池分 k 层，贪心取「每维都落在新层」的点（LH 意义）。

    平局裁决：new_cells 相同时优先「格占用计数和」最小的点——保证各维
    分层覆盖不被单维饱和挤掉（实测 12 点池、k=4 时无裁决会漏层）。
    """
    if not pool_xs:
        return []
    n_dim = len(pool_xs[0])
    lo, hi = _bounds(pool_xs)
    span = [(h - s) or 1.0 for s, h in zip(lo, hi)]
    used = [[0] * k for _ in range(n_dim)]      # [维][层] -> 占用计数

    def cells_of(i: int) -> list[int]:
        return [min(k - 1, int((v - lo[d]) / span[d] * k))
                for d, v in enumerate(pool_xs[i])]

    picked: list[int] = []
    rest = list(range(len(pool_xs)))
    while rest and len(picked) < k:
        def key(i: int) -> tuple[int, int]:
            cs = cells_of(i)
            new_cells = sum(1 for d, c in enumerate(cs) if used[d][c] == 0)
            return (-new_cells, sum(used[d][c] for d, c in enumerate(cs)))

        best = min(rest, key=key)
        picked.append(best)
        rest.remove(best)
        for d, c in enumerate(cells_of(best)):
            used[d][c] += 1
    return picked


def maximin_indices(pool_xs: list[list[float]], k: int) -> list[int]:
    """doe_full_fractional：maximin 贪心——每步选「到已选点最近距离」最大者。"""
    if not pool_xs:
        return []
    lo, hi = _bounds(pool_xs)
    span = [(h - s) or 1.0 for s, h in zip(lo, hi)]
    pts = [_normalize(x, lo, span) for x in pool_xs]
    picked = [max(range(len(pts)), key=lambda i: novelty(pts[i], []))]
    rest = [i for i in range(len(pts)) if i != picked[0]]
    while rest and len(picked) < k:
        best = max(rest, key=lambda i: min(_dist(pts[i], pts[j])
                                           for j in picked))
        picked.append(best)
        rest.remove(best)
    return picked
