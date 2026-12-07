# -*- coding: utf-8 -*-
"""§16.4 事件信封构造 + 运行时 payload 契约校验。

**为什么需要运行时校验**：``packages/contracts/tools/validate.py`` 只校验契约
文件自身（结构、互检、红线、$ref 可达），不校验代码实际发出的 payload。R3.3
接真库时逐条比对，查出四处运行时契约违规（FormulaVersionCreated /
DatasetSnapshotFrozen / DataAccepted 必填缺失或字段名不符、DataRejected 从不
发出）——静态校验器对此完全无感。本模块复用校验器的 schema 子集实现，在
``emit`` 之前把 payload 挡在契约上。

依赖方向：datahub → packages/contracts/tools（只读复用，不反向）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONTRACTS_DIR = Path(__file__).resolve().parent.parent / "packages" / "contracts"
EVENTS_SCHEMA = CONTRACTS_DIR / "events" / "events.schema.json"
CATALOG = CONTRACTS_DIR / "events" / "catalog.json"
ENVELOPE_SCHEMA = CONTRACTS_DIR / "schemas" / "envelope.schema.json"

#: §4.1 九服务（与 validate.NINE_SERVICES 同源，测试机械绑定）
NINE_SERVICES = frozenset({
    "prediction-svc", "optimization-svc", "active-learning-svc",
    "generation-svc", "experiment-svc", "data-hub-svc", "knowledge-svc",
    "auth-audit-svc", "model-lifecycle-svc",
})


class ContractViolation(ValueError):
    """payload 或信封不满足契约——发出即违约，宁可抛错不可静默放行。"""


def _load_validator():
    """按路径加载契约校验器，避免把 packages/contracts/tools 塞进 sys.path。"""
    path = CONTRACTS_DIR / "tools" / "validate.py"
    spec = importlib.util.spec_from_file_location("_contracts_validate", path)
    if spec is None or spec.loader is None:
        raise ContractViolation(f"无法加载契约校验器：{path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_VALIDATOR = None
_EVENTS_DOC: dict | None = None
_CATALOG_DOC: dict | None = None


def _validator():
    global _VALIDATOR
    if _VALIDATOR is None:
        _VALIDATOR = _load_validator()
    return _VALIDATOR


def events_doc() -> dict:
    global _EVENTS_DOC
    if _EVENTS_DOC is None:
        _EVENTS_DOC = json.loads(EVENTS_SCHEMA.read_text(encoding="utf-8"))
    return _EVENTS_DOC


def catalog_doc() -> dict:
    global _CATALOG_DOC
    if _CATALOG_DOC is None:
        _CATALOG_DOC = json.loads(CATALOG.read_text(encoding="utf-8"))
    return _CATALOG_DOC


def registered_types() -> set[str]:
    return {e["type"] for e in catalog_doc()["events"]}


def publisher_of(event_type: str) -> str:
    for e in catalog_doc()["events"]:
        if e["type"] == event_type:
            return e["publisher"]
    raise ContractViolation(f"事件 {event_type!r} 未在 catalog.json 注册")


def validate_payload(event_type: str, payload: dict) -> None:
    """按 events.schema.json 的 $defs 校验 payload；违规即抛 ContractViolation。"""
    v = _validator()
    defs = events_doc().get("$defs", {})
    if event_type not in defs:
        raise ContractViolation(
            f"事件 {event_type!r} 无 payload schema（已注册：{sorted(defs)}）")
    resolver = v.RefResolver(events_doc(), EVENTS_SCHEMA.parent)
    violations = v.Violations()
    v.validate_schema_instance(defs[event_type], payload, resolver,
                               event_type, violations)
    if not violations.ok:
        raise ContractViolation(
            f"{event_type} payload 违反契约：" + "；".join(violations.items))


def validate_envelope(envelope: dict) -> None:
    """按 envelope.schema.json 校验信封十字段。"""
    v = _validator()
    doc = json.loads(ENVELOPE_SCHEMA.read_text(encoding="utf-8"))
    resolver = v.RefResolver(doc, ENVELOPE_SCHEMA.parent)
    violations = v.Violations()
    v.validate_schema_instance(doc, envelope, resolver, "envelope", violations)
    if not violations.ok:
        raise ContractViolation(
            "事件信封违反契约：" + "；".join(violations.items))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_hash(seq: int, occurred_at: str, source: str, event_type: str,
                   data: dict, prev_hash: str) -> str:
    """审计哈希链：sha256(规范化 JSON)。与 pg_store.verify_audit 共用同一实现。

    规范化用 sort_keys + 紧凑分隔符 + ensure_ascii=False，保证库内 jsonb 读回后
    重算结果一致（键序无关）。
    """
    pre = json.dumps({"seq": seq, "occurred_at": occurred_at, "source": source,
                      "type": event_type, "data": data, "prev": prev_hash},
                     sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(pre.encode("utf-8")).hexdigest()


def idempotency_key(tenant_code: str, event_type: str,
                    aggregate_id: str, aggregate_version: str) -> str:
    """§16.4 幂等键 = (tenant_id, event_type, aggregate_id, aggregate_version)
    的规范序列化。"""
    return f"{tenant_code}:{event_type}:{aggregate_id}:{aggregate_version}"


def build_envelope(*, source: str, event_type: str, data: dict,
                   tenant_code: str, tenant_id: str,
                   event_id: str | None = None,
                   aggregate_id: str | None = None,
                   aggregate_version: str = "1",
                   correlation_id: str | None = None,
                   schema_version: str = "1.0",
                   occurred_at: str | None = None,
                   event_uuid: str | None = None) -> dict:
    """构造并校验 §16.4 信封。**先校验后返回**，违约不进库。

    ``event_id`` 是调用方幂等令牌（骨架 emit 语义，可读字符串）；
    信封 ``id`` 必须是 uuid（契约要求），两者不是同一字段。
    """
    if source not in NINE_SERVICES:
        raise ContractViolation(f"source {source!r} 非 §4.1 九服务之一")
    if event_type not in registered_types():
        raise ContractViolation(f"事件 {event_type!r} 未在 catalog.json 注册")
    expected = publisher_of(event_type)
    if source != expected:
        raise ContractViolation(
            f"{event_type} 的 publisher 应为 {expected!r}，实际 {source!r}"
            f"（§16.4 目录口径）")

    validate_payload(event_type, data)

    agg = aggregate_id or event_id or event_uuid or str(uuid.uuid4())
    envelope = {
        "id": event_uuid or str(uuid.uuid4()),
        "source": source,
        "type": event_type,
        "spec_version": "1.0",
        "time": occurred_at or now_iso(),
        "tenant_id": tenant_code,
        "correlation_id": correlation_id or str(uuid.uuid4()),
        "idempotency_key": idempotency_key(tenant_code, event_type, agg,
                                           aggregate_version),
        "schema_version": schema_version,
        "data": data,
    }
    validate_envelope(envelope)
    envelope["_event_id"] = event_id or envelope["id"]
    envelope["_aggregate_id"] = agg
    envelope["_aggregate_version"] = aggregate_version
    envelope["_tenant_uuid"] = tenant_id
    return envelope


def strip_private(envelope: dict) -> dict:
    """去掉下划线前缀的内部字段，得到可对外返回的纯信封。"""
    return {k: v for k, v in envelope.items() if not k.startswith("_")}
