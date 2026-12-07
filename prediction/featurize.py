# -*- coding: utf-8 -*-
"""FormulaSpec → 特征向量：服务侧特征化的单一入口。

B04 契约的 ``FormulaSpec``（components: material_id/phr/role + process）与
特征工厂的原始向量（FS-v1.0 八维）之间的映射在此显式化。训练侧（data-hub
导入）按同一角色约定铺开，两侧共享 ``features.FeatureFactory.transform``
（ADR-04：训练与服务同一变换，防 training-serving skew）。

映射约定（一期口径，与 data-hub 导入侧共享，改动须双侧同步）：

  * ``role=resin``        → ``resin_eq_ratio``（phr / 100，树脂为 100 份基准）
  * ``role=curing_agent`` → ``curing_agent_phr``
  * ``role=filler``       → ``filler_phr``
  * ``role=dispersant``   → ``dispersant_phr``
  * ``process.cure_temp_c``   → ``cure_temp_c``
  * ``process.cure_time_min`` → ``cure_time_h``（分钟 → 小时）
  * ``process.post_cure``（bool）→ ``post_cure_c``（true 记 150.0，false 记 0.0；
    契约是布尔而特征是温度——布尔为契约口径，温度为特征口径，一期固定换算）
  * ``process.ambient_rh_pct`` → ``test_rh_pct``（缺省 50.0）

缺角色记 0.0；未知 role 忽略（不静默丢弃其余组分）。
"""
from __future__ import annotations

ROLE_INDEX = {
    "resin": 0,          # resin_eq_ratio
    "curing_agent": 1,   # curing_agent_phr
    "filler": 2,         # filler_phr
    "dispersant": 3,     # dispersant_phr
}

POST_CURE_TEMP_C = 150.0
DEFAULT_RH_PCT = 50.0

RAW_DIM = 8              # FS-v1.0 原始特征数


class FormulaError(ValueError):
    """FormulaSpec 不满足特征化前置条件（缺必填、维度不符）。"""


def formula_to_x(formula: dict) -> list[float]:
    """契约 FormulaSpec → FS-v1.0 原始特征向量（八维）。

    纯函数；不做 QC 判定（那是 data-hub 的边界，§7.1）——只做特征化。
    """
    if not isinstance(formula, dict):
        raise FormulaError("formula 须为对象")
    components = formula.get("components")
    if not isinstance(components, list) or not components:
        raise FormulaError("formula.components 须为非空数组")
    process = formula.get("process")
    if not isinstance(process, dict):
        raise FormulaError("formula.process 须为对象")

    x = [0.0] * RAW_DIM
    for comp in components:
        if not isinstance(comp, dict) or "phr" not in comp:
            raise FormulaError("component 缺 phr")
        role = comp.get("role")
        idx = ROLE_INDEX.get(role)
        if idx is None:
            continue                    # 未知 role 忽略，不影响其余组分
        if idx == 0:                    # 树脂：phr → 归一当量配比
            x[idx] = float(comp["phr"]) / 100.0
        else:
            x[idx] = float(comp["phr"])

    if "cure_temp_c" not in process or "cure_time_min" not in process:
        raise FormulaError("process 缺必填 cure_temp_c / cure_time_min")
    x[4] = float(process["cure_temp_c"])
    x[5] = float(process["cure_time_min"]) / 60.0
    x[6] = POST_CURE_TEMP_C if process.get("post_cure") else 0.0
    x[7] = float(process.get("ambient_rh_pct", DEFAULT_RH_PCT))
    return x
