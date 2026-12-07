# -*- coding: utf-8 -*-
"""B05 数据导入 + QC 阻断级规则引擎（零第三方依赖）。

架构落点：§3.3 化工领域约束 / §6.1 九态状态机 / §7.1 质量规则引擎。
设计红线：
  * 阻断级不静默放行；命中即拒收，进失败样本库（负结果一等数据）。
  * 告警级放行但打 qc_flag=warn，训练时降权/排除。
  * 提示级进人工复核队列，不打断导入。
  * 规则声明式配置、版本内容寻址、随数据快照冻结；禁止 eval/
    任意代码执行（气隙交付与审计要求）。
"""
from .rules import Rule, RuleSet, DEFAULT_RULE_SET, LEVELS
from .qc import Finding, RowQC, QCReport, evaluate_row, blocking_problems
from .units import normalize_measurement, normalize_row
from .importer import DataImporter, ImportResult

__all__ = [
    "Rule", "RuleSet", "DEFAULT_RULE_SET", "LEVELS",
    "Finding", "RowQC", "QCReport", "evaluate_row", "blocking_problems",
    "normalize_measurement", "normalize_row",
    "DataImporter", "ImportResult",
]
