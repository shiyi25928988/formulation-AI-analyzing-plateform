# -*- coding: utf-8 -*-
"""§7.3 血缘实现：``lineage_edge`` 的写入与双向查询。

**架构口径**（§4.1 边界原则 + §7.3）：
  * ``lineage_edge`` 的写权限归 data-hub-svc（唯一写主数据的服务）；
  * 边由各写服务**在事件消费时自动追加**——本模块是事件消费者：把 §16.4
    信封按推导规则翻成边，不要求各业务方手工记血缘（漏记 = 溯源完整率失守）；
  * 对外两个查询方向：正向审计「这条预测/模型用到了哪些配方、文献」与
    反向影响面「这份配方被哪些模型、哪些实验、哪些导出使用过」（配方泄密
    或数据撤回场景）。

**边方向约定**：``src → dst`` 读作「src 消费了 dst」，即 **src 是下游、
dst 是上游来源**。于是：
  * 正向溯源（谁产生的它）= 沿 ``src→dst`` 走向源头；
  * 反向影响面（谁用了它）= 沿 ``dst→src`` 走向下游。
  relation 词汇与 DDL 注释一致：trained_on / predicted_by / derived_from /
  version_of / executed_on / accepted_from / recommended_by / featurized_by。

**溯源完整率**（验收硬指标，§8.4 证据链「结果 → 模型 → 特征 → 数据快照 →
原始配方」）：``audit()`` 对给定模型版本核对三段必需边，缺一段即 incomplete。

**去重**：001 对 lineage_edge 没有唯一约束（B01 验收时按「事件可能重放」
评估过，未加）。至少一次投递下重复消费会写重复边，故写入用「先查后插」
的应用层幂等；单语句原子化与 DB 级唯一索引列入替身清单（B 后续项）。
"""
from __future__ import annotations

from typing import Any, Callable

Edge = tuple[str, str, str, str, str]   # (src_type, src_id, dst_type, dst_id, relation)

#: 推导规则表：事件类型 → (payload → 边列表)。
#: 每条规则只消费契约 payload 里**真实存在**的字段（events.schema.json），
#: 字段缺失让 store.insert 的必填校验报错，不做静默兜底。
DERIVATIONS: dict[str, Callable[[dict], list[Edge]]] = {
    # 配方版本归属其配方（formula_version → formula）
    "FormulaVersionCreated": lambda d: [
        ("formula_version", d["formula_version_id"],
         "formula", d["formula_id"], "version_of"),
    ],
    # 模型 → 训练快照 + 特征集（§8.4 证据链两段）
    "ModelTrained": lambda d: [
        ("model", d["model_version"],
         "snapshot", d["dataset_snapshot_id"], "trained_on"),
        ("model", d["model_version"],
         "feature_set", d["feature_set_version"], "featurized_by"),
    ],
    # 实验归属其执行的配方版本
    "ExperimentCompleted": lambda d: [
        ("experiment", d["experiment_id"],
         "formula_version", d["formula_version_id"], "executed_on"),
    ],
    # 快照收下了实验结果（快照消费实验数据）
    "DataAccepted": lambda d: [
        ("snapshot", d["dataset_snapshot_id"],
         "experiment", d["experiment_id"], "accepted_from"),
    ],
    # 推荐批次由模型产生
    "RecommendationIssued": lambda d: [
        ("recommendation_batch", d["recommendation_batch_id"],
         "model", d["model_version"], "recommended_by"),
    ],
}

#: 溯源审计的三段必需边（relation → 语义说明）
AUDIT_REQUIRED = (
    ("featurized_by", "模型 → 特征集"),
    ("trained_on", "模型 → 数据快照"),
    ("derived_from", "数据快照 → 原始配方版本"),
)


class LineageWriter:
    """血缘消费者：``consume(envelope)`` 追加边；``trace`` 双向遍历。"""

    def __init__(self, store: Any):
        self.store = store

    # ---- 写入 -------------------------------------------------------------

    def _insert_edge(self, edge: Edge) -> dict | None:
        """先查后插的应用层幂等；重复边返回 None。"""
        src_type, src_id, dst_type, dst_id, relation = edge
        dup = self.store.where(
            "lineage_edge", src_type=src_type, src_id=src_id,
            dst_type=dst_type, dst_id=dst_id, relation=relation)
        if dup:
            return None
        return self.store.insert("lineage_edge", {
            "src_type": src_type, "src_id": src_id,
            "dst_type": dst_type, "dst_id": dst_id,
            "relation": relation,
        })

    def consume(self, envelope: dict) -> list[dict]:
        """消费一条事件信封，按规则表追加边。

        只需要信封的 ``type`` 与 ``data``（真实消费者从 domain_event 表回放
        时同样只读这两列）。未注册推导规则的事件类型直接跳过——血缘规则
        表后补不阻塞事件流。
        """
        data = envelope.get("data") or {}
        rule = DERIVATIONS.get(envelope.get("type", ""))
        if rule is None:
            return []
        out = []
        for edge in rule(data):
            row = self._insert_edge(edge)
            if row is not None:
                out.append(row)
        return out

    def record_snapshot_sources(self, snapshot_id: str,
                                formula_version_ids: list[str]) -> list[dict]:
        """快照冻结时的来源补录：``snapshot → derived_from → formula_version``。

        DatasetSnapshotFrozen 的 payload 只带快照 id 与哈希（不带来源行清单），
        来源关系只有 data-hub 自己在冻结现场知道——这是 §7.3「事件推导 + 写
        服务补录」的混合路径，补录同样走幂等写入。
        """
        out = []
        for fvid in formula_version_ids:
            row = self._insert_edge(
                ("snapshot", snapshot_id, "formula_version", fvid,
                 "derived_from"))
            if row is not None:
                out.append(row)
        return out

    # ---- 查询（两个方向，§7.3）--------------------------------------------

    def _edges_from(self, node_type: str, node_id: str) -> list[dict]:
        return self.store.where("lineage_edge", src_type=node_type,
                                src_id=node_id)

    def _edges_to(self, node_type: str, node_id: str) -> list[dict]:
        return self.store.where("lineage_edge", dst_type=node_type,
                                dst_id=node_id)

    def trace(self, node_type: str, node_id: str, *,
              direction: str = "forward", max_depth: int = 10) -> dict:
        """BFS 双向遍历。

        ``forward``（溯源：它用了什么）沿 src→dst；``reverse``（影响面：
        谁用了它）沿 dst→src。带环图安全（visited 去重），``max_depth`` 截断。
        """
        if direction not in ("forward", "reverse"):
            raise ValueError(f"未知方向 {direction!r}（forward / reverse）")
        root = {"type": node_type, "id": node_id, "depth": 0}
        nodes: list[dict] = [root]
        edges: list[dict] = []
        seen = {(node_type, node_id)}
        frontier = [(node_type, node_id, 0)]
        while frontier:
            ntype, nid, depth = frontier.pop(0)
            if depth >= max_depth:
                continue
            rows = (self._edges_from(ntype, nid) if direction == "forward"
                    else self._edges_to(ntype, nid))
            for r in rows:
                if direction == "forward":
                    nxt = (r["dst_type"], r["dst_id"])
                    edge_view = {"src_type": r["src_type"],
                                 "src_id": r["src_id"],
                                 "dst_type": r["dst_type"],
                                 "dst_id": r["dst_id"],
                                 "relation": r["relation"]}
                else:
                    nxt = (r["src_type"], r["src_id"])
                    edge_view = {"src_type": r["src_type"],
                                 "src_id": r["src_id"],
                                 "dst_type": r["dst_type"],
                                 "dst_id": r["dst_id"],
                                 "relation": r["relation"]}
                edges.append(edge_view)
                if nxt not in seen:
                    seen.add(nxt)
                    nodes.append({"type": nxt[0], "id": nxt[1],
                                  "depth": depth + 1})
                    frontier.append((nxt[0], nxt[1], depth + 1))
        return {"root": root, "direction": direction,
                "nodes": nodes, "edges": edges}

    # ---- 溯源完整率（验收硬指标）------------------------------------------

    def audit(self, model_version: str) -> dict:
        """核对 §8.4 证据链的模型段：模型 → 特征集 / 快照 → 配方版本。

        返回 ``{"model_version", "complete", "missing", "chain"}``；
        ``missing`` 逐段给出缺哪条必需边，供「溯源完整率 100%」验收计数
        （完整率 = complete 的模型数 / 抽审模型数）。
        """
        trained = self.store.where("lineage_edge", src_type="model",
                                   src_id=model_version, relation="trained_on")
        featurized = self.store.where("lineage_edge", src_type="model",
                                      src_id=model_version,
                                      relation="featurized_by")
        missing: list[str] = []
        if not trained:
            missing.append("trained_on: 模型 → 数据快照")
        if not featurized:
            missing.append("featurized_by: 模型 → 特征集")
        chain: dict[str, Any] = {
            "trained_on": [{"dst_type": e["dst_type"], "dst_id": e["dst_id"]}
                           for e in trained],
            "featurized_by": [{"dst_type": e["dst_type"],
                               "dst_id": e["dst_id"]} for e in featurized],
            "derived_from": [],
        }
        derived_total = 0
        for e in trained:
            rows = self.store.where(
                "lineage_edge", src_type="snapshot", src_id=e["dst_id"],
                relation="derived_from")
            derived_total += len(rows)
            chain["derived_from"].extend(
                {"dst_type": r["dst_type"], "dst_id": r["dst_id"]}
                for r in rows)
        if trained and derived_total == 0:
            missing.append("derived_from: 数据快照 → 原始配方版本")
        return {"model_version": model_version,
                "complete": not missing,
                "missing": missing,
                "chain": chain}
