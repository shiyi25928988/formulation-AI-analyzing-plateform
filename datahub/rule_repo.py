# -*- coding: utf-8 -*-
"""quality_rule 落表：规则集 ↔ 表行（§7.1，003 补列后）。

B05 的规则集原先活在 Python 配置里（``ingest/rules.py`` 的
``DEFAULT_RULE_SET``），版本只是内存里的内容指纹。落表后：

  * 规则以表行为唯一权威，``expression``（内置谓词名）与 ``scope_json``
    （2 元组）由 003 补齐——没有这两列规则无法执行、也无法按项目/材料体系过滤；
  * 版本仍是内容寻址指纹，且**与行序无关**（见 ``RuleSet._fingerprint``），
    因此「规则版本随数据快照冻结」在重新加载后依然成立；
  * 保存时**不物理删除**规则：规则集里消失的规则置 ``enabled = false``，
    历史快照仍能按当时的规则版本复现（§3.5 快照不可变）。
"""
from __future__ import annotations

from typing import Any

from ingest.rules import Rule, RuleSet

LEVEL_ORDER = {"blocking": 0, "warning": 1, "hint": 2}


class RuleRepository:
    """把 RuleSet 读写到 quality_rule 表。"""

    def __init__(self, store: Any):
        self.store = store

    # ---- 读 ---------------------------------------------------------------

    def load(self, *, enabled_only: bool = False) -> RuleSet:
        """从表行构造 RuleSet。

        呈现顺序按「级别（阻断→告警→提示）+ rule_id」，与 ``DEFAULT_RULE_SET``
        的排列意图一致；版本与顺序无关，故不影响冻结口径。
        """
        rows = self.store.where("quality_rule")
        if enabled_only:
            rows = [r for r in rows if r.get("enabled", True)]
        rules = [self._to_rule(r) for r in rows]
        rules.sort(key=lambda r: (LEVEL_ORDER.get(r.level, 9), r.rule_id))
        return RuleSet(tuple(rules))

    def get(self, rule_id: str) -> Rule | None:
        for r in self.store.where("quality_rule", rule_id=rule_id):
            return self._to_rule(r)
        return None

    @staticmethod
    def _to_rule(row: dict) -> Rule:
        scope = row.get("scope_json") or ["*", "*"]
        if isinstance(scope, str):                     # 假连接可能给字符串
            import json
            scope = json.loads(scope)
        return Rule(
            rule_id=row["rule_id"],
            level=row["level"],
            expression=row["expression"],
            scope=tuple(scope),
            message=row["message"],
            params=row.get("params_json") or {},
            enabled=bool(row.get("enabled", True)),
        )

    # ---- 写 ---------------------------------------------------------------

    def save(self, rule_set: RuleSet) -> str:
        """upsert 规则集；返回落表后的版本（应与入参一致）。

        规则集里消失的规则置 ``enabled = false``，不物理删除——历史快照按当时
        的规则版本复现时需要这些行（§3.5）。
        """
        wanted = {r.rule_id for r in rule_set.rules}
        existing = {r["rule_id"] for r in self.store.where("quality_rule")}

        for rule in rule_set.rules:
            self._upsert(rule)
        for rule_id in existing - wanted:
            self.store.update("quality_rule", self._row_id(rule_id),
                              {"enabled": False})
        return rule_set.version

    def _row_id(self, rule_id: str) -> str:
        rows = self.store.where("quality_rule", rule_id=rule_id)
        if not rows:
            raise KeyError(f"quality_rule 无 rule_id={rule_id!r}")
        return rows[0]["id"]

    def _upsert(self, rule: Rule) -> None:
        import json
        sql = (
            "INSERT INTO quality_rule"
            "  (tenant_id, rule_id, level, expression, scope_json, message,"
            "   params_json, enabled)"
            " VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s)"
            " ON CONFLICT (tenant_id, rule_id) DO UPDATE SET"
            "   level = EXCLUDED.level,"
            "   expression = EXCLUDED.expression,"
            "   scope_json = EXCLUDED.scope_json,"
            "   message = EXCLUDED.message,"
            "   params_json = EXCLUDED.params_json,"
            "   enabled = EXCLUDED.enabled"
            " RETURNING id"
        )
        params = (
            self.store.tenant_id, rule.rule_id, rule.level, rule.expression,
            json.dumps(list(rule.scope), ensure_ascii=False),
            rule.message,
            json.dumps(rule.params, ensure_ascii=False, sort_keys=True),
            rule.enabled,
        )
        with self.store.transaction() as cur:
            cur.execute(sql, params)
            cur.fetchone()

    # ---- 快照冻结 ---------------------------------------------------------

    def freeze_scope(self, rule_set: RuleSet, *, project_id: str | None = None,
                     material_system: str | None = None) -> dict:
        """生成写入 ``dataset_snapshot.scope_json`` 的规则集冻结元数据（§7.1）。

        冻结的是**版本 + 生效规则清单**，不是整份规则——快照要能回答
        「当时哪些规则生效」，而不是「当时规则表长什么样」。
        """
        effective = rule_set.for_scope(project_id=project_id,
                                       material_system=material_system)
        return {
            "qc_rule_set_version": rule_set.version,
            "qc_rule_count": len(effective),
            "qc_rule_ids": [r.rule_id for r in effective],
            "scope": {"project_id": project_id or "*",
                      "material_system": material_system or "*"},
        }
