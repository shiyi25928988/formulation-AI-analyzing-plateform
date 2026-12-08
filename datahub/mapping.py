# -*- coding: utf-8 -*-
"""表列映射与行转换：把调用方的行 dict 变成 001/003 DDL 的可写入列。

纯函数、零依赖。行键名与 DDL 列名逐字对齐——不做隐式改名，避免「内存行能写、
真库写不进」的错位在适配层被悄悄吞掉。

三类特殊列：
  * ``jsonb``  —— Python dict/list → json.dumps，SQL 侧显式 ``::jsonb`` 转换；
  * ``array``  —— Python list → text[]（psycopg 原生适配 list）；
  * ``numeric``—— 走 ``Decimal``/字符串，避免二进制浮点误差（§3.2 DECIMAL 禁浮点）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class MappingError(ValueError):
    """行数据不满足目标表的列约束（缺必填、未知列、类型不符）。"""


@dataclass(frozen=True)
class TableSpec:
    """一张表的写入规格。"""

    columns: tuple[str, ...]
    required: tuple[str, ...] = ()
    jsonb: frozenset[str] = frozenset()
    array: frozenset[str] = frozenset()
    numeric: frozenset[str] = frozenset()
    defaults: dict[str, Any] = field(default_factory=dict)
    #: 追加写表：UPDATE/DELETE 一律拒绝（DDL 触发器之外的第二道应用层守卫）
    append_only: bool = False


# 服务链路涉及的表（001 + 003 + 004）。列名与 DDL 逐字一致。
# datahub 与 experiment 两个服务共用本注册表与 pg_store（§4.1 共享主数据与
# 事件流），各自的 service 层决定可触达的子集。
TABLE_SPECS: dict[str, TableSpec] = {
    "formula": TableSpec(
        columns=("id", "tenant_id", "project_id", "code",
                 "confidentiality_level", "created_by"),
        required=("project_id", "code", "created_by"),
        defaults={"confidentiality_level": "L1_internal"},
    ),
    "formula_version": TableSpec(
        columns=("id", "tenant_id", "formula_id", "version_no", "parent_id",
                 "change_reason", "approval_status", "snapshot_json", "created_by"),
        required=("formula_id", "version_no", "snapshot_json", "created_by"),
        jsonb=frozenset({"snapshot_json"}),
        defaults={"approval_status": "draft"},
        append_only=True,
    ),
    "formula_component": TableSpec(
        columns=("id", "tenant_id", "version_id", "material_id", "batch_id",
                 "role", "mass_part", "equivalent_ratio", "note"),
        required=("version_id", "material_id", "role", "mass_part"),
        numeric=frozenset({"mass_part", "equivalent_ratio"}),
    ),
    "process_condition": TableSpec(
        columns=("id", "tenant_id", "version_id", "step_seq", "param_key",
                 "value", "unit", "normalized_value"),
        required=("version_id", "step_seq", "param_key", "unit"),
        numeric=frozenset({"value", "normalized_value"}),
    ),
    "qc_reject": TableSpec(
        columns=("id", "tenant_id", "import_batch_id", "line_no", "candidate_id",
                 "raw_row", "reason_codes", "problems", "qc_report_ref",
                 "rule_set_version"),
        required=("import_batch_id", "line_no", "raw_row", "reason_codes",
                  "qc_report_ref", "rule_set_version"),
        jsonb=frozenset({"raw_row", "problems"}),
        array=frozenset({"reason_codes"}),
        append_only=True,
    ),
    "qc_review_queue": TableSpec(
        columns=("id", "tenant_id", "import_batch_id", "line_no", "candidate_id",
                 "reasons", "status", "resolved_by", "resolved_at"),
        required=("import_batch_id", "line_no"),
        jsonb=frozenset({"reasons"}),
        defaults={"status": "pending"},
    ),
    "dataset_snapshot": TableSpec(
        columns=("id", "tenant_id", "code", "scope_json", "storage_ref",
                 "row_count", "content_hash", "created_by"),
        required=("code", "storage_ref", "content_hash", "created_by"),
        jsonb=frozenset({"scope_json"}),
        defaults={"scope_json": {}},
        append_only=True,
    ),
    "quality_rule": TableSpec(
        columns=("id", "tenant_id", "rule_id", "level", "expression",
                 "scope_json", "message", "params_json", "enabled"),
        required=("rule_id", "level", "expression", "message"),
        jsonb=frozenset({"scope_json", "params_json"}),
        defaults={"scope_json": ["*", "*"], "params_json": {}, "enabled": True},
    ),
    # ---- 血缘（001 lineage_edge，R3.6 §7.3）----
    # id/created_at 由 DDL DEFAULT 供给；去重在 lineage._insert_edge 应用层做
    # （001 无唯一约束，见 datahub/README 替身清单）。
    "lineage_edge": TableSpec(
        columns=("id", "tenant_id", "src_type", "src_id",
                 "dst_type", "dst_id", "relation"),
        required=("src_type", "src_id", "dst_type", "dst_id", "relation"),
        append_only=True,
    ),
    # ---- experiment-svc 链路的表（001 + 004，R3.4）----
    # 与 data-hub 共享主数据与事件流（§4.1），故共用同一注册表与 pg_store。
    "experiment": TableSpec(
        columns=("id", "tenant_id", "project_id", "code", "batch_id",
                 "formula_version_id", "recommendation_id", "state",
                 "state_reason", "planned_at", "finished_at", "operator_id",
                 "device_id", "priority"),
        required=("project_id", "code", "formula_version_id"),
        defaults={"state": "RECOMMENDED", "priority": "normal"},
    ),
    "test_result": TableSpec(
        columns=("id", "tenant_id", "experiment_id", "metric_id", "raw_ref",
                 "value", "raw_value", "raw_unit", "test_standard",
                 "test_condition_json", "fidelity", "qc_flag",
                 "qc_report_ref"),
        required=("experiment_id", "metric_id", "test_standard"),
        jsonb=frozenset({"test_condition_json"}),
        numeric=frozenset({"value", "raw_value"}),
        defaults={"fidelity": "experiment", "qc_flag": "pass"},
        # qc_flag/qc_report_ref 在 QC_PENDING 阶段由质量判定回写（§7.1），
        # 故不是 append-only。
    ),
    "metric_definition": TableSpec(
        columns=("id", "tenant_id", "code", "name", "unit", "direction",
                 "acceptable_range"),
        required=("code", "name", "unit", "direction"),
    ),
    "experiment_state_log": TableSpec(
        columns=("id", "tenant_id", "experiment_id", "from_state", "to_state",
                 "actor", "reason", "logged_at"),
        required=("experiment_id", "from_state", "to_state", "actor"),
        append_only=True,       # 004：状态日志不删不改，DDL 触发器兜底
    ),
    # ---- 模型工件（005，R3.10：active-learning surrogate 接真）----
    # payload 走 jsonb；checksum 由写入侧计算，读取侧复算比对。
    "model_artifact": TableSpec(
        columns=("id", "tenant_id", "model_version", "format", "payload",
                 "checksum", "created_at"),
        required=("model_version", "format", "payload", "checksum"),
        jsonb=frozenset({"payload"}),
        append_only=True,       # 005：工件版本不可变，DDL 触发器兜底
    ),
    # ---- model_registry（R3.10 读侧 + R3.11 写侧，均真 DDL 口径）----
    # lifecycle 注册行（version/stage/artifact_ref/feature_set_id/
    # dataset_snapshot_id/metrics_json）已对齐本规格——保留项 5 收口；
    # 由 lifecycle/test_lifecycle 的「列名 ⊆ 规格」断言机械钉住。
    # 说明：真库中 feature_set_id/dataset_snapshot_id 为 uuid FK，内存
    # 行为各自存储的主键形态，列名口径一致（uuid 落库属 pg 写入接线）。
    "model_registry": TableSpec(
        columns=("id", "tenant_id", "model_type", "version", "feature_set_id",
                 "dataset_snapshot_id", "metrics_json", "stage",
                 "artifact_ref", "created_at"),
        required=("model_type", "version", "feature_set_id",
                  "dataset_snapshot_id", "artifact_ref"),
        jsonb=frozenset({"metrics_json"}),
        defaults={"stage": "registered", "metrics_json": {}},
    ),
    "doe_design": TableSpec(
        columns=("id", "tenant_id", "project_id", "code", "method",
                 "params_json", "created_at"),
        required=("project_id", "code", "method"),
        jsonb=frozenset({"params_json"}),
        defaults={"params_json": {}},
    ),
    "feature_set": TableSpec(
        columns=("id", "tenant_id", "version", "definition_hash",
                 "generator_version", "created_at"),
        required=("version", "definition_hash", "generator_version"),
    ),
    # ---- recommendation（001 §9 + 006 补 batch_code，R3.13 批次落表）----
    # 契约批次标识 recommendation_batch_id（RB-YYYYMMDD-xxxxxxxx，AL 服务
    # _batch_id 生成）在 001 无处可放——同类缺口第四次出现（state_log 004 /
    # expression 003 / 事件信封 003 / priority 004），006 补 batch_code 列
    # UNIQUE(tenant_id, batch_code)，批次可反查、experiment 可按 code 解析。
    # batch_id 为 uuid FK → doe_design（候选池批次）；input_snapshot_id 为
    # uuid FK → dataset_snapshot（行口径）；契约 provenance 仍走 code。
    # 非 append-only：采纳时 experiment-svc 回写 state/decided_by/decided_at。
    "recommendation": TableSpec(
        columns=("id", "tenant_id", "project_id", "batch_id", "batch_code",
                 "candidates_json", "scores_json", "model_version",
                 "constraint_set_version", "input_snapshot_id", "state",
                 "decided_by", "decided_at", "created_at"),
        required=("project_id", "batch_code", "candidates_json",
                  "scores_json", "model_version", "constraint_set_version",
                  "input_snapshot_id"),
        jsonb=frozenset({"candidates_json", "scores_json"}),
        defaults={"state": "proposed"},
    ),
}

#: 003 的 domain_event 由 pg_store.emit 专用写入，不走通用 insert
EVENT_TABLES = frozenset({"domain_event", "domain_event_chain_head"})


def to_decimal(value: Any) -> Decimal | None:
    """数值列转 Decimal。float 先转 str 再转 Decimal，避免二进制误差。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise MappingError(f"numeric 列不接受 bool: {value!r}")
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except Exception as exc:  # noqa: BLE001
            raise MappingError(f"numeric 列无法解析 {value!r}: {exc}") from exc
    raise MappingError(f"numeric 列不接受 {type(value).__name__}")


def build_insert(table: str, row: dict, *, tenant_id: str) -> tuple[str, list]:
    """返回 (SQL, 参数列表)。tenant_id 由存储层注入，不接受行内覆盖。"""
    spec = TABLE_SPECS.get(table)
    if spec is None:
        raise MappingError(f"未登记的表 {table!r}（可用：{sorted(TABLE_SPECS)}）")

    unknown = set(row) - set(spec.columns) - {"created_at", "updated_at"}
    if unknown:
        raise MappingError(
            f"{table}: 行含未知列 {sorted(unknown)}"
            f"（DDL 列：{sorted(spec.columns)}）")

    merged = {**spec.defaults, **{k: v for k, v in row.items()
                                  if k in spec.columns}}
    missing = [c for c in spec.required if merged.get(c) is None]
    if missing:
        raise MappingError(f"{table}: 缺必填列 {missing}")

    cols: list[str] = []
    params: list = []
    for col in spec.columns:
        if col == "tenant_id":
            cols.append(col)
            params.append(tenant_id)
            continue
        if col not in merged:
            continue                      # 交给 DDL DEFAULT（id / created_at …）
        val = merged[col]
        if col in spec.jsonb:
            cols.append(col)
            params.append(json.dumps(val, ensure_ascii=False, sort_keys=True))
        elif col in spec.array:
            if not isinstance(val, (list, tuple)):
                raise MappingError(f"{table}.{col}: 需为 list，实际 {type(val).__name__}")
            cols.append(col)
            params.append(list(val))
        elif col in spec.numeric:
            cols.append(col)
            params.append(to_decimal(val))
        else:
            cols.append(col)
            params.append(val)

    placeholders = []
    for col in cols:
        if col in spec.jsonb:
            placeholders.append("%s::jsonb")
        elif col in spec.numeric:
            placeholders.append("%s::numeric")
        else:
            placeholders.append("%s")
    sql = (f"INSERT INTO {table} ({', '.join(cols)}) "
           f"VALUES ({', '.join(placeholders)}) RETURNING *")
    return sql, params


def build_select(table: str, match: dict, *, tenant_id: str,
                 columns: tuple[str, ...] | None = None) -> tuple[str, list]:
    """按等值条件查询；租户条件由 RLS 强制，这里再显式加一道便于断言失败定位。"""
    spec = TABLE_SPECS.get(table)
    if spec is None and table not in EVENT_TABLES:
        raise MappingError(f"未登记的表 {table!r}")
    allowed = set(spec.columns) if spec else {"id", "tenant_id", "type",
                                              "event_id", "aggregate_id",
                                              "correlation_id", "occurred_at",
                                              "seq", "source", "data",
                                              "prev_hash", "hash",
                                              "idempotency_key",
                                              "schema_version", "spec_version"}
    unknown = set(match) - allowed
    if unknown:
        raise MappingError(f"{table}: 查询条件含未知列 {sorted(unknown)}")

    cols = ", ".join(columns) if columns else "*"
    where = ["tenant_id = %s"]
    params: list = [tenant_id]
    for k, v in match.items():
        if k in (spec.jsonb if spec else frozenset()):
            where.append(f"{k} = %s::jsonb")
            params.append(json.dumps(v, ensure_ascii=False, sort_keys=True))
        else:
            where.append(f"{k} = %s")
            params.append(v)
    return f"SELECT {cols} FROM {table} WHERE {' AND '.join(where)}", params
