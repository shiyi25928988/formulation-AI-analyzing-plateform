# -*- coding: utf-8 -*-
"""§7.1 声明式质量规则集。

规则字段对齐架构：`rule_id, level, expression, scope, message`，另加
`params`（结构化阈值）与 `enabled`。`expression` 只允许内置谓词名——
禁止 eval / exec，气隙交付与审计口径下规则必须是可枚举、可复现的。

版本 = 规则内容 canonical JSON 的 sha256（内容寻址），随快照冻结。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

LEVELS = ("blocking", "warning", "hint")
GLOBAL_SCOPE = ("*", "*")


# ---------------------------------------------------------------------------
# 内置谓词：返回 (hit, detail)。hit=True 表示命中该规则（违规）。
# 只接受结构化参数与上下文，不执行任意表达式。
# ---------------------------------------------------------------------------

def _x(row: dict) -> list:
    v = row.get("x")
    return v if isinstance(v, (list, tuple)) else []


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _vector_shape(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    v = row.get("x")
    dim = params.get("expected_dim", 8)
    if not isinstance(v, (list, tuple)) or len(v) != dim:
        return True, f"expected {dim} dims, got {type(v).__name__}/{len(v) if isinstance(v, (list, tuple)) else '-'}"
    return False, ""


def _no_null(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    if any(v is None for v in _x(row)):
        return True, "null feature value"
    return False, ""


def _non_negative(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    bad = [i for i, v in enumerate(_x(row)) if _num(v) and v < 0]
    return (True, f"negative at index {bad}") if bad else (False, "")


def _positive_field(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    i = params["index"]
    v = _x(row)[i] if i < len(_x(row)) else None
    if not _num(v):
        return True, "field missing or non-numeric"
    return (True, f"value {v}") if v <= params.get("min", 0) else (False, "")


def _min_field(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    i = params["index"]
    v = _x(row)[i] if i < len(_x(row)) else None
    if not _num(v):
        return True, "field missing or non-numeric"
    return (True, f"value {v} < {params['min']}") if v < params["min"] else (False, "")


def _range_field(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    i = params["index"]
    v = _x(row)[i] if i < len(_x(row)) else None
    if not _num(v):
        return True, "field missing or non-numeric"
    if v < params.get("min", float("-inf")) or v > params.get("max", float("inf")):
        return True, f"value {v} outside [{params.get('min')}, {params.get('max')}]"
    return False, ""


def _unit_required(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    # 行未携带 measurements/units 时该规则不适用（骨架的纯配方向量行）；
    # 一旦携带指标值就必须带基准单位，否则阻断（§3.3 单位缺失红线）。
    if "measurements" not in row and "units" not in row:
        return False, ""
    units = row.get("units") or {}
    measured = row.get("measurements") or {}
    metrics = [c for c in params.get("metrics", []) if c in measured]
    missing = [c for c in metrics if not units.get(c)]
    return (True, f"missing unit: {missing}") if missing else (False, "")


def _duplicate_key(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    key = (row.get("formula_code"), row.get("batch_id"))
    if key == (None, None):
        return False, ""
    seen = ctx.setdefault("seen_keys", set())
    if key in seen:
        return True, f"duplicate formula/batch {key}"
    seen.add(key)
    return False, ""


def _phr_basis(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    """phr 基准一致性：给出 components 时校验树脂基准。骨架行无组分则跳过。"""
    comps = row.get("components")
    if not isinstance(comps, dict) or not comps:
        return False, ""
    basis = params.get("resin_phr", 100.0)
    resin = comps.get(params.get("resin_key", "resin"))
    if resin is None:
        return False, ""
    if abs(float(resin) - basis) > params.get("tolerance", 1e-6):
        return True, f"resin phr {resin} != basis {basis}"
    return False, ""


def _coa_expired(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    until = row.get("coa_valid_until")
    today = ctx.get("import_date", "")
    if not until or not today:
        return False, ""
    return (True, f"COA expired {until}") if str(until) < str(today) else (False, "")


def _test_standard_baseline(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    base = ctx.get("project_baseline")
    std = row.get("test_standard")
    if not base or not std or std == base:
        return False, ""
    return True, f"{std} != project baseline {base}"


def _metric_out_of_3sigma(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    stats = ctx.get("baseline_stats") or {}
    measured = row.get("measured") or {}
    out = []
    for code, val in measured.items():
        s = stats.get(code)
        if not s or not _num(val):
            continue
        if abs(val - s["mean"]) > 3.0 * s["std"]:
            out.append(code)
    return (True, f"metrics beyond 3sigma: {out}") if out else (False, "")


def _property_missing(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    if "properties" not in row:
        return False, ""
    props = row.get("properties") or {}
    missing = [p for p in params.get("required", []) if p not in props]
    return (True, f"missing properties: {missing}") if missing else (False, "")


def _naming_convention(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    ident = str(row.get("id", ""))
    pattern = params.get("pattern", r"^[A-Z]+-\d{3,}$")
    return (False, "") if re.match(pattern, ident) else (True, f"id {ident!r}")


def _free_text_risk(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    notes = str(row.get("notes", ""))
    hit = [k for k in params.get("keywords", []) if k in notes]
    return (True, f"notes contain {hit}") if hit else (False, "")


def _literature_duplicate(row: dict, params: dict, ctx: dict) -> tuple[bool, str]:
    ref = row.get("literature_ref")
    if not ref:
        return False, ""
    seen = ctx.setdefault("seen_literature", {})
    if ref in seen and seen[ref] != row.get("version"):
        return True, f"literature {ref} multiple versions"
    seen[ref] = row.get("version")
    return False, ""


PREDICATES: dict[str, Callable[[dict, dict, dict], tuple[bool, str]]] = {
    "vector_shape": _vector_shape,
    "no_null": _no_null,
    "non_negative": _non_negative,
    "positive_field": _positive_field,
    "min_field": _min_field,
    "range_field": _range_field,
    "unit_required": _unit_required,
    "duplicate_key": _duplicate_key,
    "phr_basis": _phr_basis,
    "coa_expired": _coa_expired,
    "test_standard_baseline": _test_standard_baseline,
    "metric_out_of_3sigma": _metric_out_of_3sigma,
    "property_missing": _property_missing,
    "naming_convention": _naming_convention,
    "free_text_risk": _free_text_risk,
    "literature_duplicate": _literature_duplicate,
}


# ---------------------------------------------------------------------------
# 规则与规则集
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    rule_id: str
    level: str
    expression: str
    scope: tuple[str, ...]
    message: str
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"illegal rule level: {self.level}")
        if self.expression not in PREDICATES:
            raise ValueError(f"unknown predicate (eval forbidden): {self.expression}")
        if not isinstance(self.scope, tuple) or len(self.scope) != 2:
            raise ValueError("scope must be a 2-tuple, e.g. ('material_system', 'epoxy')")

    def to_dict(self) -> dict:
        return {"rule_id": self.rule_id, "level": self.level,
                "expression": self.expression, "scope": list(self.scope),
                "message": self.message, "params": self.params,
                "enabled": self.enabled}

    @staticmethod
    def from_dict(d: dict) -> "Rule":
        return Rule(rule_id=d["rule_id"], level=d["level"],
                    expression=d["expression"], scope=tuple(d["scope"]),
                    message=d["message"], params=d.get("params", {}),
                    enabled=d.get("enabled", True))


@dataclass(frozen=True)
class RuleSet:
    """不可变规则集。version = 规则内容指纹；变更即新版本，快照可复现。"""

    rules: tuple[Rule, ...]
    version: str = ""

    def __post_init__(self) -> None:
        if not self.version:
            object.__setattr__(self, "version", self._fingerprint())

    def _fingerprint(self) -> str:
        """内容寻址指纹，**与规则顺序无关**。

        指纹按 rule_id 排序后计算：``rules`` 的顺序只影响 QC 报告的呈现次序
        （默认集按 R 阻断 → W 告警 → H 提示排列），不应改变版本。落表后
        （quality_rule，003）数据库返回行序不保证，若指纹依赖顺序，同一份
        规则集重新加载会算出不同版本，「规则版本随快照冻结」（§7.1）即失效。
        """
        blob = json.dumps([r.to_dict() for r in sorted(self.rules,
                                                       key=lambda r: r.rule_id)],
                          sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return "QC-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    def for_scope(self, project_id: str | None = None,
                  material_system: str | None = None) -> tuple[Rule, ...]:
        """全局规则始终启用；项目/材料体系规则按精确 scope 叠加。"""
        wanted = {("*", "*")}
        if project_id:
            wanted.add(("project", project_id))
        if material_system:
            wanted.add(("material_system", material_system))
        return tuple(r for r in self.rules if r.enabled and r.scope in wanted)

    def override(self, rule: Rule) -> "RuleSet":
        """返回替换/新增一条规则后的新规则集（原对象不变）。"""
        rules = [r for r in self.rules if r.rule_id != rule.rule_id]
        rules.append(rule)
        rules.sort(key=lambda r: r.rule_id)
        return RuleSet(tuple(rules))

    def to_dict(self) -> dict:
        return {"version": self.version,
                "rules": [r.to_dict() for r in self.rules]}

    @staticmethod
    def from_config(config: list[dict]) -> "RuleSet":
        return RuleSet(tuple(Rule.from_dict(d) for d in config))


# 默认规则集：§3.3 三级口径的合成实现（全合成数据，无真实配方）。
# 顺序即报告顺序；骨架 legacy 断言依赖 message 中的关键字，勿改文案。
DEFAULT_RULE_SET = RuleSet(tuple([
    Rule("R-01", "blocking", "vector_shape", GLOBAL_SCOPE,
         "schema: feature vector malformed", {"expected_dim": 8}),
    Rule("R-02", "blocking", "no_null", GLOBAL_SCOPE,
         "missing: null feature value"),
    Rule("R-03", "blocking", "non_negative", GLOBAL_SCOPE,
         "domain: negative component / process value"),
    Rule("R-04", "blocking", "positive_field", GLOBAL_SCOPE,
         "domain: resin_eq_ratio must be positive", {"index": 0, "min": 0}),
    Rule("R-05", "blocking", "min_field", GLOBAL_SCOPE,
         "process: cure_temp below activation window",
         {"index": 4, "min": 120.0}),
    Rule("R-06", "blocking", "min_field", GLOBAL_SCOPE,
         "process: cure_time below minimum", {"index": 5, "min": 1.0}),
    Rule("R-07", "blocking", "unit_required", GLOBAL_SCOPE,
         "unit: missing measurement unit",
         {"metrics": ["tg_like", "lap_shear_like"]}),
    Rule("R-08", "blocking", "duplicate_key", GLOBAL_SCOPE,
         "duplicate: same formula and batch already imported"),
    Rule("R-09", "blocking", "phr_basis", GLOBAL_SCOPE,
         "domain: phr basis inconsistent", {"resin_phr": 100.0}),
    Rule("R-10", "blocking", "range_field", GLOBAL_SCOPE,
         "domain: equivalent ratio out of chemical range",
         {"index": 0, "min": 0.1, "max": 100.0}),
    Rule("W-01", "warning", "coa_expired", GLOBAL_SCOPE,
         "warning: batch COA expired"),
    Rule("W-02", "warning", "test_standard_baseline", GLOBAL_SCOPE,
         "warning: test standard differs from project baseline"),
    Rule("W-03", "warning", "metric_out_of_3sigma", GLOBAL_SCOPE,
         "warning: measured metric beyond historical 3sigma"),
    Rule("W-04", "warning", "property_missing", GLOBAL_SCOPE,
         "warning: component property missing", {"required": ["density"]}),
    Rule("H-01", "hint", "naming_convention", GLOBAL_SCOPE,
         "hint: naming convention violated"),
    Rule("H-02", "hint", "free_text_risk", GLOBAL_SCOPE,
         "hint: free text may contain sensitive info",
         {"keywords": ["secret", "confidential", "客户"]}),
    Rule("H-03", "hint", "literature_duplicate", GLOBAL_SCOPE,
         "hint: literature has multiple versions"),
]))
