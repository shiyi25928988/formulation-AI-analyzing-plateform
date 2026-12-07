# -*- coding: utf-8 -*-
"""§3.3 单位与量纲归一：统一到基准单位，保留原始值与原始单位以便审计。

测试条件（温度/湿度/试样厚度/固化制度）属于特征而非元数据，归一只处理
量纲，不折叠测试条件（见骨架 x 向量末尾四位）。
"""
from __future__ import annotations

BASE_UNITS: dict[str, tuple[str, dict[str, float]]] = {
    "thermal_conductivity": ("W/(m*K)", {
        "W/(m*K)": 1.0, "W/mK": 1.0, "mW/(m*K)": 0.001,
    }),
    "volume_resistivity": ("ohm*cm", {
        "ohm*cm": 1.0, "Ω·cm": 1.0, "ohm*m": 100.0,
    }),
    "viscosity": ("mPa*s", {
        "mPa*s": 1.0, "mPa.s": 1.0, "cP": 1.0, "Pa*s": 1000.0,
    }),
    "tg": ("degC", {"degC": 1.0, "C": 1.0, "°C": 1.0, "K": None}),
    "lap_shear": ("MPa", {"MPa": 1.0, "kPa": 0.001, "Pa": 1e-6}),
}


class UnitError(ValueError):
    pass


def normalize_measurement(code: str, value: float, unit: str) -> dict:
    """返回基准单位值 + 原始值/单位（审计双留）。K 与 degC 为平移换算。"""
    if code not in BASE_UNITS:
        raise UnitError(f"unsupported measurement code: {code}")
    base, factors = BASE_UNITS[code]
    if unit not in factors:
        raise UnitError(f"unsupported unit {unit!r} for {code}")
    factor = factors[unit]
    converted = (value - 273.15) if factor is None else value * factor
    return {"code": code, "value": round(converted, 6), "unit": base,
            "raw_value": value, "raw_unit": unit}


def normalize_row(row: dict) -> dict:
    """复制行并写入 measurements_normalized；无测量值时原样返回（no-op）。"""
    out = dict(row)
    measurements = row.get("measurements") or {}
    units = row.get("units") or {}
    if not measurements:
        return out
    normalized = {}
    for code, value in measurements.items():
        u = units.get(code)
        if not u:
            raise UnitError(f"measurement {code!r} missing unit")
        normalized[code] = normalize_measurement(code, value, u)
    out["measurements_normalized"] = normalized
    return out
