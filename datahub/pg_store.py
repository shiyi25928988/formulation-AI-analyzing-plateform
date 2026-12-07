# -*- coding: utf-8 -*-
"""PostgreSQL 存储适配层：与 SkeletonStore 同名同义的读写入口，后端是真库。

**为什么不是「把内存 dict 换成 SQL」**：接真库暴露了内存替身掩盖的三类问题——
DDL 列与行键错位（quality_rule 缺 expression/scope）、主数据必须解析
（formula_component.material_id 非空）、事件信封在库里无处可放（003 新增
domain_event）。本层把这些显式化：列映射在 ``mapping``，主数据解析在这里，
信封构造与契约校验在 ``events``。

**RLS 立场**：租户隔离由 ``app.tenant_id`` 会话变量 + FORCE ROW LEVEL SECURITY
在数据库侧强制（§18.3）。本层只负责 ``SET app.tenant_id``，**不做应用层租户
过滤**——应用层再过滤一遍会掩盖策略失效，让「RLS 被绕过」这类事故静默通过。
查询里显式带 ``tenant_id = %s`` 只是为了让断言失败时能定位，不是安全边界。

**依赖**：psycopg（v3）为可选依赖，仅 ``connect()`` 需要；传入已有连接时
不导入 psycopg，单元测试用假连接即可覆盖全部逻辑。
"""
from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

from . import events as ev
from .mapping import (EVENT_TABLES, TABLE_SPECS, MappingError, build_insert,
                      build_select)

GENESIS = "GENESIS"
DEFAULT_ROLE = "adhe_app_rw"


class StoreError(Exception):
    pass


class AppendOnlyError(StoreError):
    pass


class DuplicateEventError(StoreError):
    pass


class TenantNotFound(StoreError):
    pass


class MasterDataNotFound(StoreError):
    pass


def _sqlstate(exc: BaseException) -> str | None:
    for attr in ("sqlstate", "pgcode"):
        val = getattr(exc, attr, None)
        if isinstance(val, str):
            return val
    return None


def _is_unique_violation(exc: BaseException) -> bool:
    return _sqlstate(exc) == "23505" or type(exc).__name__ == "UniqueViolation"


def to_jsonable(value: Any) -> Any:
    """DB 行 → 可 JSON 序列化（Decimal → str，保留精度不转 float）。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


class PostgresStore:
    """单租户上下文的 PostgreSQL 存储。"""

    def __init__(self, conn: Any, *, tenant_code: str = "T-0001",
                 role: str | None = DEFAULT_ROLE, actor: str = "datahub"):
        self.conn = conn
        self.tenant_code = tenant_code
        self.role = role
        self.actor = actor
        self._tenant_id: str | None = None
        self._master_cache: dict[tuple[str, str], str] = {}

    # ---- 连接与事务 -------------------------------------------------------

    @classmethod
    def connect(cls, dsn: str, **kwargs) -> "PostgresStore":
        try:
            import psycopg  # noqa: PLC0415  可选依赖，仅此处需要
        except ImportError as exc:  # pragma: no cover - 环境相关
            raise StoreError(
                "PostgresStore.connect 需要 psycopg（pip install psycopg）；"
                "单元测试可传入假连接，不需要该依赖") from exc
        return cls(psycopg.connect(dsn, autocommit=False), **kwargs)

    @contextmanager
    def transaction(self):
        """一个事务 = 一次 RLS 上下文设置 + 一次提交。

        ``SET ROLE`` 与 ``SET app.tenant_id`` 必须落在事务内且在语句之前；
        plpgsql 子事务回滚会撤销块内的 SET，所以不用 DO 块设置。
        """
        cur = self.conn.cursor()
        try:
            if self.role:
                cur.execute(f"SET ROLE {self.role}")
            cur.execute("SET app.tenant_id = %s", (self.tenant_id,))
            yield cur
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cur.close()

    # ---- 主数据解析（契约 code → DDL uuid） -------------------------------

    @property
    def tenant_id(self) -> str:
        if self._tenant_id is None:
            self._tenant_id = self._resolve_tenant()
        return self._tenant_id

    def _resolve_tenant(self) -> str:
        """按 code 解析租户 uuid。

        **不能走** ``transaction()``——那个上下文要 ``SET app.tenant_id``，
        而本方法正是为了拿到该值，会无限递归。``tenant`` 表也不在 001 的 RLS
        清单里（必须先有租户上下文才能谈隔离），所以此处无需设置上下文。
        """
        cur = self.conn.cursor()
        try:
            if self.role:
                cur.execute(f"SET ROLE {self.role}")
            cur.execute("SELECT id FROM tenant WHERE code = %s",
                        (self.tenant_code,))
            row = cur.fetchone()
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            cur.close()
        if row is None:
            raise TenantNotFound(
                f"租户 code={self.tenant_code!r} 不存在；"
                f"先建租户或检查 X-Tenant-Id")
        return str(row[0])

    def resolve_master(self, table: str, code: str) -> str:
        """按 code 解析 project / material / material_batch 的 uuid。"""
        if table not in ("project", "material", "material_batch", "formula"):
            raise MappingError(f"不支持按 code 解析 {table!r}")
        key = (table, code)
        if key in self._master_cache:
            return self._master_cache[key]
        with self.transaction() as cur:
            cur.execute(f"SELECT id FROM {table} WHERE tenant_id = %s AND code = %s",
                        (self.tenant_id, code))
            row = cur.fetchone()
        if row is None:
            raise MasterDataNotFound(
                f"{table} code={code!r} 在租户 {self.tenant_code!r} 下不存在")
        self._master_cache[key] = str(row[0])
        return self._master_cache[key]

    # ---- 基础 CRUD -------------------------------------------------------

    def insert(self, table: str, row: dict) -> dict:
        sql, params = build_insert(table, row, tenant_id=self.tenant_id)
        try:
            with self.transaction() as cur:
                cur.execute(sql, params)
                got = cur.fetchone()
                cols = [d[0] for d in cur.description]
        except Exception as exc:
            if _is_unique_violation(exc):
                raise StoreError(f"{table}: 唯一约束冲突 {row.get('code') or row.get('import_batch_id')}") from exc
            raise
        return to_jsonable(dict(zip(cols, got)))

    def get(self, table: str, row_id: str) -> dict | None:
        sql, params = build_select(table, {"id": row_id},
                                   tenant_id=self.tenant_id)
        with self.transaction() as cur:
            cur.execute(sql, params)
            got = cur.fetchone()
            if got is None:
                return None
            cols = [d[0] for d in cur.description]
        return to_jsonable(dict(zip(cols, got)))

    def where(self, table: str, **match) -> list[dict]:
        sql, params = build_select(table, match, tenant_id=self.tenant_id)
        with self.transaction() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
        return [to_jsonable(dict(zip(cols, r))) for r in rows]

    def update(self, table: str, row_id: str, patch: dict) -> dict:
        spec = TABLE_SPECS.get(table)
        if spec is None:
            raise MappingError(f"未登记的表 {table!r}")
        if spec.append_only:
            raise AppendOnlyError(
                f"append-only 表 {table}：UPDATE 被拒（DDL 触发器之外的应用层守卫）")
        unknown = set(patch) - set(spec.columns) - {"updated_at"}
        if unknown:
            raise MappingError(f"{table}: patch 含未知列 {sorted(unknown)}")
        sets, params = [], []
        for col, val in patch.items():
            if col not in spec.columns:
                continue
            if col in spec.jsonb:
                sets.append(f"{col} = %s::jsonb")
                params.append(json.dumps(val, ensure_ascii=False, sort_keys=True))
            elif col in spec.numeric:
                from .mapping import to_decimal
                sets.append(f"{col} = %s::numeric")
                params.append(to_decimal(val))
            else:
                sets.append(f"{col} = %s")
                params.append(val)
        if not sets:
            raise MappingError(f"{table}: patch 无有效列")
        params.extend([row_id, self.tenant_id])
        sql = (f"UPDATE {table} SET {', '.join(sets)} "
               f"WHERE id = %s AND tenant_id = %s RETURNING *")
        with self.transaction() as cur:
            cur.execute(sql, params)
            got = cur.fetchone()
            if got is None:
                raise StoreError(f"{table}/{row_id} not found")
            cols = [d[0] for d in cur.description]
        return to_jsonable(dict(zip(cols, got)))

    # ---- 事件信封 + 审计哈希链（§16.4 + §18.2 第 10 步） ------------------

    def emit(self, source: str, event_type: str, payload: dict,
             event_id: str | None = None,
             aggregate_id: str | None = None,
             aggregate_version: str = "1",
             correlation_id: str | None = None) -> dict:
        """发布事件：先过契约校验，再串行化取链头，写 domain_event + 推进链头。

        幂等：同租户重复 ``event_id`` 抛 DuplicateEventError（至少一次投递的
        重放安全，§16.4）；幂等键按 §16.4 四元组规范序列化。
        """
        envelope = ev.build_envelope(
            source=source, event_type=event_type, data=payload,
            tenant_code=self.tenant_code, tenant_id=self.tenant_id,
            event_id=event_id, aggregate_id=aggregate_id,
            aggregate_version=aggregate_version, correlation_id=correlation_id)

        try:
            with self.transaction() as cur:
                # 串行化哈希链：同租户并发 emit 必须拿到连续 seq 与正确 prev_hash
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (f"domain_event:{self.tenant_id}",))
                cur.execute(
                    "SELECT last_seq, last_hash FROM domain_event_chain_head "
                    "WHERE tenant_id = %s", (self.tenant_id,))
                head = cur.fetchone()
                seq = (head[0] + 1) if head else 1
                prev_hash = head[1] if head else GENESIS

                occurred_at = envelope["time"]
                digest = ev.canonical_hash(seq, occurred_at, source, event_type,
                                           payload, prev_hash)
                cur.execute(
                    "INSERT INTO domain_event ("
                    "  id, tenant_id, seq, event_id, source, type, spec_version,"
                    "  occurred_at, correlation_id, idempotency_key,"
                    "  schema_version, aggregate_id, aggregate_version,"
                    "  data, prev_hash, hash"
                    ") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)",
                    (envelope["id"], self.tenant_id, seq,
                     envelope["_event_id"], source, event_type,
                     envelope["spec_version"], occurred_at,
                     envelope["correlation_id"], envelope["idempotency_key"],
                     envelope["schema_version"], envelope["_aggregate_id"],
                     envelope["_aggregate_version"],
                     json.dumps(payload, ensure_ascii=False, sort_keys=True),
                     prev_hash, digest))
                cur.execute(
                    "INSERT INTO domain_event_chain_head (tenant_id, last_seq, last_hash)"
                    " VALUES (%s,%s,%s)"
                    " ON CONFLICT (tenant_id) DO UPDATE"
                    "   SET last_seq = EXCLUDED.last_seq,"
                    "       last_hash = EXCLUDED.last_hash,"
                    "       updated_at = now()",
                    (self.tenant_id, seq, digest))
        except Exception as exc:
            if _is_unique_violation(exc):
                raise DuplicateEventError(
                    f"重复事件（event_id={envelope['_event_id']!r} 或幂等键"
                    f" {envelope['idempotency_key']!r} 已存在）") from exc
            raise
        envelope["_seq"] = seq
        envelope["_hash"] = digest
        return envelope

    def verify_audit(self) -> tuple[bool, int | None]:
        """逐条重算哈希链；返回 (是否完整, 首个断裂序号)。"""
        with self.transaction() as cur:
            cur.execute(
                "SELECT seq, occurred_at, source, type, data, prev_hash, hash"
                "  FROM domain_event WHERE tenant_id = %s ORDER BY seq",
                (self.tenant_id,))
            rows = cur.fetchall()
        prev = GENESIS
        for seq, occurred_at, source, etype, data, prev_hash, digest in rows:
            if prev_hash != prev:
                return False, seq
            ts = occurred_at.isoformat() if hasattr(occurred_at, "isoformat") \
                else str(occurred_at)
            if ev.canonical_hash(seq, ts, source, etype, data, prev) != digest:
                return False, seq
            prev = digest
        return True, None

    def trace(self, correlation_id: str) -> list[dict]:
        """审计反查：按 correlation_id 或 aggregate_id 拉出事件时间线。"""
        with self.transaction() as cur:
            cur.execute(
                "SELECT * FROM domain_event WHERE tenant_id = %s"
                "  AND (correlation_id = %s OR aggregate_id = %s OR event_id = %s)"
                " ORDER BY seq",
                (self.tenant_id, correlation_id, correlation_id, correlation_id))
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
        return [to_jsonable(dict(zip(cols, r))) for r in rows]
