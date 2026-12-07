# -*- coding: utf-8 -*-
"""OOD 两级处置（§15.3 / §4.3）：包络检测器（合成替身，接口即生产口径）。

与 ``skeleton/pipeline._ood_level`` 同一判据，抽为可注入组件（预测服务
无状态，包络在启动时随模型工件一起装配）：

  * 训练集包络之外 1 维 → ``advisory``（返回数值但强制 advisory_only）；
  * 包络外扩 10% 仍在外（累计 ≥2 处）→ ``severe``（拒答该指标，
    绝不返回看似合理的数字——§4.3 红线）。

生产替换为 §5.3 的 OOD 检测器（如孤立森林 / 马氏距离），``level(x)``
接口不变。
"""
from __future__ import annotations


class EnvelopeOOD:
    """训练特征包络的两级 OOD 检测。"""

    def __init__(self, envelope: list[list[float]] | None = None):
        self._cols: list[list[float]] | None = None
        if envelope:
            self._cols = [list(col) for col in zip(*envelope)]

    def level(self, x: list[float]) -> str:
        """返回 none / advisory / severe。无包络（未装配）一律 severe。"""
        if not self._cols:
            return "severe"
        outside = 0
        for i, col in enumerate(self._cols):
            if i >= len(x):
                break
            lo, hi = min(col), max(col)
            rng = max(hi - lo, 1e-9)
            if x[i] < lo or x[i] > hi:
                outside += 1
                if x[i] < lo - 0.10 * rng or x[i] > hi + 0.10 * rng:
                    outside += 1
        if outside >= 2:
            return "severe"
        return "advisory" if outside == 1 else "none"
