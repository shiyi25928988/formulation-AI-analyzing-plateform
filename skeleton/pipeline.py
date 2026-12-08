# -*- coding: utf-8 -*-
"""§18.2 十步 walking skeleton 的端到端链路实现（合成数据，零第三方依赖）。

与架构的对应：
  步骤 1  导入 + 阻断级 QC           → §7.1 / B05 正式规则引擎（三路处置）
  步骤 2  版本化快照 + 单位归一       → §3.5 dataset_snapshot（T0 语义）
  步骤 3  特征工厂固定 feature_set_version → §5.1 / ADR-04
  步骤 4  双指标训练 + conformal 校准 + G0–G5 注册 → §5.2 / §5.5（B09 单一门禁来源）
  步骤 5  单点预测：数值+区间+溯源+OOD → §4.3（必返字段全部实现）
  步骤 6  约束过滤下的批次推荐        → §5.4（不确定性采样，批量去冗余）
  步骤 7  录入实验结果 → QC → 新快照  → §6.1 九态状态机
  步骤 8  触发重训，正式门禁通过 → 新版本入册  → §5.5（lifecycle.gates，production-rel）
  步骤 9  下一轮推荐与上一轮不同      → 闭环可见性（B03 验收要点）
  步骤 10 全过程审计可反查            → store.verify_audit / trace

合成世界复用 tests/replay.synthetic（单一事实来源）：协同窄脊 + 实验噪声。
第二指标 lap_shear_like 在本模块定义（演示多任务；生产为 LightGBM 多任务）。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import sys
import os
import uuid
from datetime import datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests.replay import synthetic as world          # noqa: E402  合成世界单一来源
from active_learning.surrogate import TreeEnsemble   # noqa: E402  生产 surrogate 实现


def _snapshot_code() -> str:
    """契约 DatasetSnapshotId pattern：``SNP-YYYYMMDD-xxxxxxxx``。

    R3.13 口径分流：快照**行主键**是 uuid（001 DDL FK 图谱），SNP pattern
    是**契约标识**落 ``code`` 列——事件与 provenance 继续用 code。
    """
    return (f"SNP-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
            f"-{uuid.uuid4().hex[:8]}")
from features import factory as ffactory             # noqa: E402  特征单一来源（B07）
from ingest import (                                 # noqa: E402  B05：QC 单一来源
    DEFAULT_RULE_SET, DataImporter, blocking_problems,
)
from skeleton.store import (                         # noqa: E402
    INTERVAL_LEVELS, StoreError, _now,
)

# ---- 第二指标（多任务演示）：拉剪类指标，简单非线性 + 噪声 --------------------

def _lap_shear_truth(x: list[float]) -> float:
    eq, ca, fill, disp, temp, time, post, rh = x
    v = 14.0
    v += 6.0 * math.tanh((ca - 15.0) / 8.0)
    v -= 0.04 * fill
    v += 2.0 * math.tanh((time - 3.0) / 2.0)
    v += 1.5 * math.tanh((temp - 140.0) / 30.0)
    v -= 0.3 * max(rh - 60.0, 0.0)
    return v


METRICS = {
    "tg_like": {"unit": "degC", "target_min": world.TARGET_MIN,
                "higher_better": True, "noise": world.NOISE_SIGMA,
                "truth": world.true_value},
    "lap_shear_like": {"unit": "MPa", "target_min": 20.0,
                       "higher_better": True, "noise": 0.8,
                       "truth": _lap_shear_truth},
}


# ---- 阻断级 QC（B05 单一来源：ingest 规则引擎，§3.3 / §7.1） ----------------

def qc_check_row(row: dict) -> list[str]:
    """兼容旧签名：返回阻断原因列表；空列表 = 通过。红线：阻断级不静默放行。"""
    return blocking_problems(row, DEFAULT_RULE_SET)


def _quantile(sorted_vals: list[float], level: float) -> float:
    """split-conformal 分位数（保守取整）。"""
    n = len(sorted_vals)
    if n == 0:
        return float("inf")
    idx = min(n - 1, max(0, math.ceil(level * (n + 1)) - 1))
    return sorted_vals[idx]


class SkeletonPipeline:
    def __init__(self, store, seed: int = 7, rule_set=None,
                 gate_caliber: str = "production-rel"):
        self.store = store
        self.rng = random.Random(seed)
        self.seed = seed
        # B05：QC 规则集可配置（默认 §3.3 三级口径）；版本随快照冻结。
        self.qc_rule_set = rule_set or DEFAULT_RULE_SET
        self.qc_report = None
        # B09：门禁与注册口径统一走 lifecycle（单一事实来源），骨架不再
        # 自带简化门禁；model_type 与生命周期编排一致，版本号空间独立。
        self.gate_caliber = gate_caliber
        self.model_type = "lgbm-reg"
        self.model = {}                   # metric_code -> TreeEnsemble（生产实现）
        self.calib = {}                   # metric_code -> {level: half_width}
        self.eval_rows = None             # 固定评估集（门禁可比性）
        self.feature_set_version = None
        self.feature_factory = None       # B07：版本化特征工厂实例
        self.snapshot_id = None           # 契约口径：SNP pattern code
        self.snapshot_uuid = None         # 行 FK 口径：dataset_snapshot.uuid
        self.model_version = None
        self.prev_eval_rmse = None
        self.performed_ids: set[str] = set()
        # 跨代际固定评估集：排除出训练集的行 id（B09 G2「固定评估集」
        # 可比性；新一代继承上一代 eval_rows 时同步设置）
        self.exclude_from_train: set[str] = set()

    # ---- 步骤 1：导入 + 阻断级 QC -----------------------------------------

    def step1_import(self, raw_rows: list[dict]) -> dict:
        """B05 正式导入链路：规则集判定 → 三路处置 → 主数据落位 + QC 报告。"""
        importer = DataImporter(self.store, rule_set=self.qc_rule_set,
                                project_id=self.store.project_id)
        imported = importer.import_rows(raw_rows, batch_id=f"IMP-{self.seed}",
                                        event_id=f"IMP-{self.seed}")
        self.qc_report = imported.report
        accepted = []
        for item in imported.accepted:
            row = item["row"]
            f = self.store.insert("formula", {
                "tenant_id": self.store.tenant_id, "code": f"F-{row['id']}"})
            fv = self.store.insert("formula_version", {
                "tenant_id": self.store.tenant_id, "formula_id": f["id"],
                "version": 1, "candidate_id": row["id"], "x": row["x"],
                "measured": row.get("measured", {}),
                "qc_flag": item["qc_flag"],
                "qc_report_ref": item["qc_report_ref"],
            })
            # 组分（phr 类）与工艺条件分表落位（§3 领域模型语义）
            names = world.FEATURE_NAMES
            for i, name in enumerate(names[:4]):
                self.store.insert("formula_component", {
                    "tenant_id": self.store.tenant_id,
                    "formula_version_id": fv["id"], "name": name,
                    "phr": row["x"][i]})
            for i, name in enumerate(names[4:], start=4):
                self.store.insert("process_condition", {
                    "tenant_id": self.store.tenant_id,
                    "formula_version_id": fv["id"], "name": name,
                    "value": row["x"][i]})
            accepted.append(fv)
            # 契约 FormulaVersionCreated 必填 formula_id / formula_version_id /
            # version，且 additionalProperties=false——每版本一条，不发聚合 count。
            self.store.emit("data-hub-svc", "FormulaVersionCreated",
                            {"formula_id": f["id"],
                             "formula_version_id": fv["id"],
                             "version": 1},
                            event_id=f"FVC-{self.seed}-{row['id']}")
        return {"accepted": accepted, "blocked": imported.blocked,
                "warnings": imported.warnings,
                "review_queue": imported.review_queue,
                "qc_report": imported.report.to_dict(),
                "rule_set_version": self.qc_rule_set.version}

    # ---- 步骤 2：版本化快照 + 单位归一 -------------------------------------

    def step2_snapshot(self, label: str) -> str:
        rows = self.store.where("formula_version")
        row_ids = [r["id"] for r in rows]
        # 快照内容哈希：冻结即写（§16.5 强一致）。覆盖行 ID 集合 + 规则集版本，
        # 任一变化即新哈希——快照可复现性由此可验证，而不只是「存了个 ID」。
        basis = json.dumps(
            {"row_ids": row_ids,
             "qc_rule_set_version": self.qc_rule_set.version,
             "label": label},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        content_hash = "sha256:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()
        # R3.13 真 DDL 口径（001 dataset_snapshot）：行主键 uuid（FK 图谱），
        # 契约标识走 code（SNP pattern）；骨架元数据（label/行清单/归一/
        # QC 冻结）进 scope_json——快照可复现性与 B05 冻结语义不弱化。
        code = _snapshot_code()
        snap = self.store.insert("dataset_snapshot", {
            "tenant_id": self.store.tenant_id, "code": code,
            "scope_json": {
                "label": label, "row_ids": row_ids,
                "unit_normalization": {
                    "phr": "as-recorded (already normalized, DECIMAL(12,4))",
                    "temp": "degC", "time": "h", "rh": "%"},
                # B05：规则版本与 QC 报告随快照冻结（§7.1），训练可复现。
                "qc_rule_set_version": self.qc_rule_set.version,
                "qc_report_ref": (self.qc_report.batch_id
                                  if self.qc_report else None),
            },
            "storage_ref": f"minio://snapshots/{code}.json",
            "row_count": len(rows),
            "content_hash": content_hash,
            "created_by": "skeleton",
        })
        self.snapshot_id = code
        self.snapshot_uuid = snap["id"]
        # 契约 DatasetSnapshotFrozen：dataset_snapshot_id 走 DatasetSnapshotId
        # pattern（SNP-YYYYMMDD-xxxxxxxx），content_hash 32–128 字符。
        self.store.emit("data-hub-svc", "DatasetSnapshotFrozen",
                        {"dataset_snapshot_id": code,
                         "content_hash": content_hash,
                         "train_row_count": len(rows)},
                        event_id=f"SNAP-{label}")
        return code

    # ---- 步骤 3：特征工厂（单一事实来源 + 版本化 + 审批注册，B07） ----------

    def step3_feature_set(self) -> str:
        """feature_set_version 取自版本化特征工厂（features.factory，
        训练与服务共用同一实现）。版本 FS-vX.Y 对齐 B04 契约 pattern；
        指纹 = 定义内容哈希。feature_set 行走真 DDL 列口径（001 §9：
        version / definition_hash / generator_version，R3.11 对齐）；
        指纹经审计事件与 metrics_json 可反查（ADR-04）。"""
        factory = ffactory.get_approved()          # 未注册（draft）即拒绝
        self.feature_factory = factory
        fp = factory.fingerprint()
        if not self.store.where("feature_set", version=factory.version):
            self.store.insert("feature_set", {
                "tenant_id": self.store.tenant_id,
                "version": factory.version,
                "definition_hash": fp,
                "generator_version": "features.factory"})
            self.store.emit("model-lifecycle-svc", "FeatureSetRegistered",
                            {"feature_set_version": factory.version,
                             "fingerprint": fp},
                            event_id=f"FSREG-{factory.version}")
        self.feature_set_version = factory.version
        return factory.version

    # ---- 步骤 4：双指标训练 + conformal 三档 -------------------------------

    def _training_rows(self) -> list[dict]:
        return [r for r in self.store.where("formula_version")
                if r.get("measured")
                and r["id"] not in self.exclude_from_train]

    def _split(self, rows: list[dict]) -> tuple[list[dict], list[dict]]:
        """确定性切分：尾部 25% 为评估集（首轮固定后不再变，保证门禁可比）。"""
        k = max(4, len(rows) // 4)
        return rows[:-k], rows[-k:]

    def _feat(self, x: list[float]) -> list[float]:
        """统一特征变换入口：训练与服务共用同一实现（B07 / ADR-04）。
        step3 未调用时退化为恒等（仅供底层单测使用）。"""
        if self.feature_factory is None:
            return list(x)
        return self.feature_factory.transform(x)

    def _fit_one(self, code: str, train_rows: list[dict]) -> None:
        X = [self._feat(r["x"]) for r in train_rows]
        y = [r["measured"][code] for r in train_rows]
        # 生产 surrogate 实现（R3.11）：TreeEnsemble 与回放 BaggedEnsemble
        # 同 seed 同输入逐位一致（active_learning 等价测试钉住），
        # 训练产物即可序列化落 model_artifact（save_artifact 口径）。
        model = TreeEnsemble(n_trees=25, seed=self.seed)
        model.fit(X, y)
        holdout = self.eval_rows or []
        resid = sorted(abs(model.predict(self._feat(r["x"])) - r["measured"][code])
                       for r in holdout)
        self.model[code] = model
        self.calib[code] = {lv: _quantile(resid, float(lv)) for lv in INTERVAL_LEVELS}

    # ---- 门禁 + 注册（B09 单一来源：lifecycle.gates / lifecycle.store） ----

    def _next_model_version(self) -> str:
        """契约 ModelVersion pattern：``M-v<major>.<minor>.<patch>``。

        R3.3 起骨架与生命周期编排共用同一版本号空间（两者都数 model_registry
        的行数取下一个 major），不再用 SK-xxx / MV-xxx 隔离——契约 pattern
        只接受 semver，隔离前缀会直接违约。
        """
        n = len(self.store.where("model_registry"))
        return f"M-v{n + 1}.0.0"

    def _register_candidate(self, model_version: str, *,
                            prev_rmse: dict | None,
                            train_rows: list) -> dict:
        """G0–G5 → T0 注册。失败 = 不入册 + ModelGateFailed，旧版本继续服务。

        R3.11：注册即落工件——门禁全过先 ``save_artifact``（append-only
        model_artifact，训练产物 = TreeEnsemble 序列化），再入册真 DDL
        列口径行（version/stage/artifact_ref…）；门禁失败不落工件
        （append-only 表不允许为失败候选留下孤儿工件）。
        """
        from lifecycle.gates import run_register_gate     # 延迟导入，避免循环
        from lifecycle.pipeline import (artifact_payload_from,
                                        feature_set_id_of)
        from lifecycle.store import ModelLifecycleStore

        report = run_register_gate(self, prev_rmse=prev_rmse,
                                   caliber=self.gate_caliber,
                                   train_rows=train_rows)
        m = report["metrics"]
        row = ModelLifecycleStore(self.store).register(
            model_version=model_version, model_type=self.model_type,
            artifact_payload=artifact_payload_from(self),
            feature_set_version=m.get("feature_set_version"),
            feature_set_id=feature_set_id_of(self.store,
                                             m.get("feature_set_version")),
            dataset_snapshot_id=self.snapshot_uuid,
            dataset_snapshot_code=self.snapshot_id,
            gate_report={k: report[k]
                         for k in ("passed", "checked_rules", "results")},
            metrics=m)
        if row is None:
            failed = [r for r in report["results"] if r["status"] == "FAIL"]
            raise StoreError(f"gate failed ({report.failed_rule}): {failed}")
        self.model_version = model_version
        return report

    def step4_train(self) -> dict:
        rows = self._training_rows()
        train_rows, eval_rows = self._split(rows)
        if self.eval_rows is None:
            self.eval_rows = eval_rows          # 首轮固定，门禁跨轮可比
        for code in METRICS:
            self._fit_one(code, train_rows)
        mv = self._next_model_version()
        self.store.emit("model-lifecycle-svc", "ModelTrained",
                        {"model_version": mv,
                         "model_version_of": self.model_type,
                         "dataset_snapshot_id": self.snapshot_id,
                         "feature_set_version": self.feature_set_version,
                         "metrics": {c: self._eval_rmse(c) for c in METRICS}},
                        event_id=f"MT-{mv}")
        gate = self._register_candidate(mv, prev_rmse=None,
                                        train_rows=train_rows)
        return {"model_version": mv, "train_n": len(train_rows),
                "eval_n": len(eval_rows), "gate_report": gate}

    def _eval_rmse(self, code: str) -> float:
        n = len(self.eval_rows)
        if n == 0:
            return 0.0
        sse = sum((self.model[code].predict(self._feat(r["x"])) - r["measured"][code]) ** 2
                  for r in self.eval_rows)
        return round(math.sqrt(sse / n), 3)

    # ---- 步骤 5：单点预测（必返：数值 + 三档区间 + provenance + OOD） --------

    def _ood_level(self, x: list[float]) -> str:
        """OOD 两级处置的合成替身：训练集包络之外 advisory，
        包络外扩 10% 仍在外（多于一维）→ severe 拒答。
        生产替换为 §5.3 的 OOD 检测器，接口不变。"""
        rows = self._training_rows()
        if not rows:
            return "severe"
        cols_t = [self._feat(r["x"]) for r in rows]   # 特征空间与训练一致（B07）
        outside = 0
        for i in range(len(x)):
            col = [t[i] for t in cols_t]
            lo, hi = min(col), max(col)
            rng_ = max(hi - lo, 1e-9)
            if x[i] < lo or x[i] > hi:
                outside += 1
                if x[i] < lo - 0.10 * rng_ or x[i] > hi + 0.10 * rng_:
                    outside += 1
        if outside >= 2:
            return "severe"
        return "advisory" if outside == 1 else "none"

    def step5_predict(self, x: list[float]) -> dict:
        x = self._feat(list(x))          # 与训练同一变换（B07 单一来源）
        ood = self._ood_level(x)
        result = {"request_id": f"REQ-{self.rng.randrange(10**9):09d}",
                  "provenance": {"model_version": self.model_version,
                                 "feature_set_version": self.feature_set_version,
                                 "snapshot_id": self.snapshot_id},
                  "predictions": []}
        for code in METRICS:
            if ood == "severe":
                # §4.3 红线：severe 拒答该指标，绝不返回看似合理的数字
                result["predictions"].append({"metric": code, "value": None,
                                              "intervals": None,
                                              "ood_level": "severe",
                                              "reason": "OOD severe: refuse to answer"})
                continue
            v = self.model[code].predict(x)
            intervals = {lv: [round(v - self.calib[code][lv], 3),
                              round(v + self.calib[code][lv], 3)]
                         for lv in INTERVAL_LEVELS}
            result["predictions"].append({
                "metric": code, "unit": METRICS[code]["unit"],
                "value": round(v, 3),
                "intervals": intervals, "ood_level": ood,
                "advisory_only": ood == "advisory"})
        self.store.insert("prediction_log", {
            "tenant_id": self.store.tenant_id,
            "request_id": result["request_id"],
            "model_version": self.model_version,
            "feature_set_version": self.feature_set_version,
            "snapshot_id": self.snapshot_id, "result": result})
        return result

    # ---- 步骤 6：约束过滤下的批次推荐 --------------------------------------

    def step6_recommend(self, n: int = 1) -> list[dict]:
        pool = [r for r in self.store.where("formula_version")
                if r["candidate_id"] not in self.performed_ids
                and world.is_feasible(r["x"])]
        scored = []
        for r in pool:
            std = self.model["tg_like"].predict_std(self._feat(r["x"]))
            scored.append({"candidate_id": r["candidate_id"],
                           "fv_id": r["id"], "x": r["x"],
                           "score": round(std, 4)})
        scored.sort(key=lambda s: -s["score"])
        top = scored[:n]
        # 批次 ID 先定，再写行：契约 RecommendationIssued 是**批次**事件
        # （candidates 为数组），事件与行靠 recommendation_batch_id 关联。
        # 注意不用 DDL 的 recommendation.batch_id——那是 uuid FK → doe_design，
        # 与契约的字符串批次标识不是一回事。
        batch_id = f"RECB-{self.seed}-{len(self.store.where('recommendation')) + 1}"
        recs = []
        for s in top:
            rec = self.store.insert("recommendation", {
                "tenant_id": self.store.tenant_id,
                "recommendation_batch_id": batch_id,
                "candidate_id": s["candidate_id"],
                "formula_version_id": s["fv_id"],
                "model_version": self.model_version,
                "feature_set_version": self.feature_set_version,
                "snapshot_id": self.snapshot_id,
                "strategy": "uncertainty_sampling", "score": s["score"]})
            recs.append(rec)
        self.store.emit("active-learning-svc", "RecommendationIssued",
                        {"recommendation_batch_id": batch_id,
                         "candidates": [
                             {"candidate_id": s["candidate_id"],
                              "x": list(s["x"]),
                              "expected_gain": s["score"]}
                             for s in top],
                         "strategy": "uncertainty_sampling",
                         "model_version": self.model_version},
                        event_id=f"REC-{batch_id}")
        return recs

    # ---- 步骤 7：录入实验结果 → QC → 新快照（九态状态机走全） ----------------

    def step7_writeback(self, rec_id: str, measured: dict | None = None,
                        qc_pass: bool = True) -> dict:
        rec = self.store.get("recommendation", rec_id)
        fv = self.store.get("formula_version", rec["formula_version_id"])
        exp = self.store.insert("experiment", {
            "tenant_id": self.store.tenant_id,
            "code": f"EXP-{rec['candidate_id']}",
            "formula_version_id": fv["id"], "recommendation_id": rec_id,
            "state": "RECOMMENDED"})
        if measured is None:
            measured = {code: round(METRICS[code]["truth"](fv["x"])
                                    + self.rng.gauss(0, METRICS[code]["noise"]), 3)
                        for code in METRICS}
        # 九态主线：RECOMMENDED → ... → QC_PENDING → ACCEPTED / REJECTED
        for state in ("REVIEWED", "SCHEDULED", "IN_PROGRESS", "COMPLETED",
                      "QC_PENDING"):
            self.store.update("experiment", exp["id"], {"state": state})
        self.store.emit("experiment-svc", "ExperimentCompleted",
                        {"experiment_id": exp["id"],
                         "formula_version_id": fv["id"],
                         "completed_at": _now(),
                         "has_results": True})
        if qc_pass:
            self.store.update("experiment", exp["id"],
                              {"state": "ACCEPTED"})
            for code, val in measured.items():
                self.store.insert("test_result", {
                    "tenant_id": self.store.tenant_id,
                    "experiment_id": exp["id"], "metric_code": code,
                    "value": val})
            fv2 = self.store.insert("formula_version", {
                "tenant_id": self.store.tenant_id,
                "formula_id": fv["formula_id"],
                "version": 2, "candidate_id": fv["candidate_id"],
                "x": fv["x"], "measured": measured})
            self.performed_ids.add(fv["candidate_id"])
            # 先冻结快照再发 DataAccepted：契约必填 dataset_snapshot_id，
            # 原来的顺序（先发事件后建快照）根本拿不到该字段。
            snap = self.step2_snapshot(label=f"after-{rec['candidate_id']}")
            # publisher 口径：§16.4 目录规定 DataAccepted 由 data-hub-svc 发布
            # （质量判定归 data-hub），不是 auth-audit-svc。
            self.store.emit("data-hub-svc", "DataAccepted",
                            {"experiment_id": exp["id"],
                             "formula_version_id": fv2["id"],
                             "dataset_snapshot_id": snap,
                             "fidelity": "experiment"})
            return {"experiment_id": exp["id"], "snapshot_id": snap,
                    "measured": measured, "qc_pass": True}
        else:
            # QC 不过 → REJECTED 进失败样本库（负结果一等数据，不回退不删除）
            self.store.update("experiment", exp["id"],
                              {"state": "REJECTED",
                               "state_reason": "qc: measured out of spec window"})
            # 契约 DataRejected 必填 experiment_id + reason_codes；此前从不发出，
            # 实验级拒收在事件流里完全不可见。
            self.store.emit("data-hub-svc", "DataRejected",
                            {"experiment_id": exp["id"],
                             "reason_codes": ["QC-MEASURED-OUT-OF-SPEC"]})
            return {"experiment_id": exp["id"], "qc_pass": False,
                    "state": "REJECTED"}

    # 新样本以新 formula_version 行进入下一轮训练集（快照冻结不可变）：
    # _training_rows 按 measured 字段过滤，天然纳入，无需回写快照。

    # ---- 步骤 8：触发重训 + 门禁 -------------------------------------------

    def step8_retrain(self) -> dict:
        """触发重训 → G0–G5 正式门禁 → T0 注册（失败=不入册，旧版本继续服务）。

        保留项 4 收口：不再自带「RMSE 漂移 ≤0.5×噪声」简化门禁，门禁单一
        来源为 ``lifecycle.gates.run_register_gate``（口径 ``self.gate_caliber``）。
        G1 传入本次实际训练行——增量重训的训练集与首轮 ``_split`` 不同，
        按 ``_split`` 复现会误判不可复现。
        """
        prev_rmse = {c: self._eval_rmse(c) for c in METRICS}
        old_version = self.model_version
        rows = self._training_rows()
        train_rows = [r for r in rows
                      if r["id"] not in {e["id"] for e in self.eval_rows}]
        for code in METRICS:
            self._fit_one(code, train_rows)
        new_rmse = {c: self._eval_rmse(c) for c in METRICS}
        mv = self._next_model_version()
        self.store.emit("model-lifecycle-svc", "ModelTrained",
                        {"model_version": mv,
                         "model_version_of": self.model_type,
                         "dataset_snapshot_id": self.snapshot_id,
                         "feature_set_version": self.feature_set_version,
                         "metrics": new_rmse},
                        event_id=f"MT-{mv}")
        gate = self._register_candidate(mv, prev_rmse=prev_rmse,
                                        train_rows=train_rows)
        self.prev_eval_rmse = prev_rmse
        return {"model_version": mv, "retrain_of": old_version,
                "rmse_before": prev_rmse, "rmse_after": new_rmse,
                "gate": "pass", "gate_report": gate}

    # ---- 步骤 9 + 10：闭环可见性与审计反查 ----------------------------------

    def step9_compare(self, probe_x: list[float]) -> dict:
        """同一点位前后两次预测 + 两轮推荐 top1 对比。"""
        pred = self.step5_predict(probe_x)
        recs = self.step6_recommend(n=1)
        return {"prediction": pred, "top_recommendation": recs[0]}

    def step10_audit(self, correlation_id: str) -> dict:
        ok, bad = self.store.verify_audit()
        return {"chain_ok": ok, "broken_at": bad,
                "timeline": self.store.trace(correlation_id)}
