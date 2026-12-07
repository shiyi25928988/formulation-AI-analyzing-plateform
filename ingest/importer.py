# -*- coding: utf-8 -*-
"""导入编排：规则集 → 逐行 QC → 三路处置 + QC 报告 + 事件留痕。

三路（§3.3 / §6.1）：
  放行（pass/hint）→ 调用方写入主数据；hint 另进人工复核队列
  告警（warning）  → 放行但 qc_flag=warn，训练时降权/排除
  阻断（blocking） → 进失败样本库 qc_reject，绝不进主数据/训练集

QC 报告含规则集版本（内容寻址）、行号与命中规则 ID，随数据快照冻结；
修正后重导入以新批次追加，原始阻断行留在失败样本库不删改。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .qc import QCReport, evaluate_row
from .rules import DEFAULT_RULE_SET, RuleSet


@dataclass
class ImportResult:
    accepted: list[dict] = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    review_queue: list[dict] = field(default_factory=list)
    report: QCReport | None = None
    rule_set_version: str = ""


class DataImporter:
    """零第三方依赖；store 只需提供 insert(table, row) / emit(...) 接口。"""

    def __init__(self, store: Any = None, rule_set: RuleSet = DEFAULT_RULE_SET,
                 project_id: str | None = None,
                 material_system: str | None = None,
                 import_date: str = ""):
        self.store = store
        self.rule_set = rule_set
        self.project_id = project_id
        self.material_system = material_system
        self.import_date = import_date

    def import_rows(self, rows: list[dict], batch_id: str = "IMP-BATCH",
                    event_id: str | None = None, emit: bool = True,
                    project_baseline: str | None = None,
                    baseline_stats: dict | None = None) -> ImportResult:
        ctx: dict[str, Any] = {
            "import_date": self.import_date,
            "project_baseline": project_baseline,
            "baseline_stats": baseline_stats or {},
        }
        report = QCReport(batch_id=batch_id,
                          rule_set_version=self.rule_set.version,
                          scope={"project_id": self.project_id or "*",
                                 "material_system": self.material_system or "*"})
        result = ImportResult(report=report,
                              rule_set_version=self.rule_set.version)
        for line_no, row in enumerate(rows, start=1):
            qc = evaluate_row(row, self.rule_set, line_no=line_no,
                              project_id=self.project_id,
                              material_system=self.material_system, ctx=ctx)
            report.rows.append(qc)
            rule_ids = [f.rule_id for f in qc.findings]

            if qc.level == "blocking":
                # 失败样本库：负结果一等数据，记录行号/规则/规则版本，不回退不删除。
                reject = None
                if self.store is not None:
                    reject = self.store.insert("qc_reject", {
                        "tenant_id": getattr(self.store, "tenant_id", None),
                        # 列名对齐 003 DDL 的 import_batch_id（不是 batch_id）：
                        # 行内的 row["batch_id"] 是**材料批次**，另一概念。
                        "import_batch_id": batch_id, "line_no": line_no,
                        "candidate_id": qc.candidate_id,
                        "raw_row": dict(row), "reason_codes": rule_ids,
                        "problems": qc.problems("blocking"),
                        "qc_report_ref": batch_id,
                        "rule_set_version": self.rule_set.version,
                    })
                result.blocked.append({
                    "candidate_id": qc.candidate_id, "line_no": line_no,
                    "problems": qc.problems("blocking"),
                    "rule_ids": rule_ids,
                    "reject_id": reject["id"] if reject else None,
                })
                # 导入行维度的阻断明细事件（R3.3 补录）。FormulaImported 只带
                # 聚合 blocked_count，明细原先无事件可发；DataRejected 是
                # experiment_id 维度的实验 QC 拒收，两者不可互换。
                if emit and reject is not None:
                    payload = {
                        "import_batch_id": batch_id,
                        "line_no": line_no,
                        "reason_codes": rule_ids,
                        "rule_set_version": self.rule_set.version,
                        "qc_reject_id": reject["id"],
                    }
                    if qc.candidate_id is not None:
                        payload["candidate_id"] = qc.candidate_id
                    self.store.emit(
                        "data-hub-svc", "ImportRowRejected", payload,
                        event_id=f"IRR-{batch_id}-{line_no}")
                continue

            qc_flag = "warn" if qc.level == "warning" else "pass"
            hints = [f for f in qc.findings if f.level == "hint"]
            if hints:
                entry = {"import_batch_id": batch_id, "line_no": line_no,
                         "candidate_id": qc.candidate_id,
                         "reasons": [f.message for f in hints]}
                if self.store is not None:
                    self.store.insert("qc_review_queue", entry)
                result.review_queue.append(entry)

            item = {"candidate_id": qc.candidate_id, "row": row,
                    "normalized": qc.normalized,
                    "qc_flag": qc_flag, "qc_report_ref": batch_id,
                    "line_no": line_no, "findings": rule_ids}
            result.accepted.append(item)
            if qc.level == "warning":
                result.warnings.append(item)

        if emit and self.store is not None:
            self.store.emit(
                "data-hub-svc", "FormulaImported",
                {"import_batch_id": batch_id,
                 "row_count": report.row_count,
                 "blocked_count": report.blocked},
                event_id=event_id or f"IMP-{batch_id}")
        return result
