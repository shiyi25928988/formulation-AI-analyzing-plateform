# -*- coding: utf-8 -*-
"""§3.3 / §7.1 QC 判定：逐行规则求值 + QC 报告（含行号/规则版本）。

判定优先级：blocking > warning > hint > pass。阻断级绝不静默放行；
告警级放行但打 qc_flag=warn；提示级进人工复核队列。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .rules import DEFAULT_RULE_SET, PREDICATES, RuleSet
from .units import UnitError, normalize_row

LEVEL_ORDER = {"pass": 0, "hint": 1, "warning": 2, "blocking": 3}


@dataclass(frozen=True)
class Finding:
    rule_id: str
    level: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {"rule_id": self.rule_id, "level": self.level,
                "message": self.message, "detail": self.detail}


@dataclass(frozen=True)
class RowQC:
    line_no: int
    candidate_id: str | None
    level: str
    findings: tuple[Finding, ...]
    normalized: dict[str, Any] = field(default_factory=dict, repr=False)

    def problems(self, level: str = "blocking") -> list[str]:
        return [f.message for f in self.findings if f.level == level]

    def to_dict(self) -> dict:
        return {"line_no": self.line_no, "candidate_id": self.candidate_id,
                "level": self.level,
                "findings": [f.to_dict() for f in self.findings]}


@dataclass
class QCReport:
    batch_id: str
    rule_set_version: str
    scope: dict[str, str]
    rows: list[RowQC] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.rows if r.level in ("pass", "hint"))

    @property
    def warned(self) -> int:
        return sum(1 for r in self.rows if r.level == "warning")

    @property
    def blocked(self) -> int:
        return sum(1 for r in self.rows if r.level == "blocking")

    def to_dict(self) -> dict:
        return {"batch_id": self.batch_id,
                "rule_set_version": self.rule_set_version,
                "scope": self.scope, "row_count": self.row_count,
                "passed": self.passed, "warned": self.warned,
                "blocked": self.blocked,
                "rows": [r.to_dict() for r in self.rows]}


def evaluate_row(row: dict, rule_set: RuleSet = DEFAULT_RULE_SET,
                 line_no: int = 0, project_id: str | None = None,
                 material_system: str | None = None,
                 ctx: dict | None = None) -> RowQC:
    """按规则集判定单行。ctx 携带批次级状态（重复键、基线、导入日期）。"""
    context = ctx if ctx is not None else {}
    findings: list[Finding] = []
    try:
        normalized = normalize_row(row)
    except UnitError as exc:
        # 单位缺失/不支持是阻断级：with findings 留痕，不让异常静默通过。
        normalized = dict(row)
        findings.append(Finding("R-07", "blocking",
                                "unit: missing measurement unit", str(exc)))
    rules = rule_set.for_scope(project_id=project_id,
                               material_system=material_system)
    for rule in rules:
        if rule.rule_id == "R-07" and findings and findings[0].rule_id == "R-07":
            continue
        hit, detail = PREDICATES[rule.expression](normalized, rule.params, context)
        if hit:
            findings.append(Finding(rule.rule_id, rule.level,
                                    rule.message, detail))
    level = "pass"
    for f in findings:
        if LEVEL_ORDER[f.level] > LEVEL_ORDER[level]:
            level = f.level
    return RowQC(line_no=line_no, candidate_id=row.get("id"),
                 level=level, findings=tuple(findings), normalized=normalized)


def blocking_problems(row: dict, rule_set: RuleSet = DEFAULT_RULE_SET,
                      project_id: str | None = None,
                      material_system: str | None = None) -> list[str]:
    """兼容骨架旧签名：返回阻断原因文案列表，空列表 = 放行。"""
    qc = evaluate_row(row, rule_set, project_id=project_id,
                      material_system=material_system)
    return qc.problems("blocking")
