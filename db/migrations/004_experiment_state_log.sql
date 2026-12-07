-- ============================================================================
-- 004_experiment_state_log.sql —— experiment-svc 可运行化所需的存储补齐（R3.4）
--
-- 背景：001 落地后，experiment 表的状态迁移由 experiment_transition_guard
-- 触发器强制白名单，但「迁移历史」无处可放——B04 契约
-- experiment-svc.json 的 ExperimentView 明确要求 state_log（追加写的状态
-- 日志，可审计反查），001 中没有对应表。这是内存替身与静态校验都无法
-- 发现的真实缺口（同 003 的三类问题：只有接真库/对契约才看得见）。
--
-- 设计：
--   * experiment_state_log 追加写（append-only，reject_mutation 触发器）：
--     状态日志是审计数据，「改历史」比改现状更危险。
--   * from_state/to_state 用 001 的 experiment_state 枚举，白名单合法性
--     由应用服务（experiment/machine.py，镜像 001 白名单）在写库前判定，
--     DDL 触发器（experiment_transition_guard）在库侧兜底。
--   * 列名用 logged_at 而非契约字段名 at——AT 是 PostgreSQL 保留字
--     （同 003 修掉的 window 教训），JSON 视图层再做映射。
--   * 授权最小化：app_rw 只给 SELECT, INSERT——追加写表不需要
--     UPDATE/DELETE 权限，比 003 的「全量授权 + 触发器兜底」更紧
--     （权限缺失时 SQL 直接报错，比触发器异常更早暴露误用）。
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- 0. experiment 补列：priority（B04 契约 createExperiment 有 priority
--    枚举 normal/high，001 漏列——契约字段在库里无处可放，同类缺口的
--    第三次出现：state_log（本迁移）、quality_rule expression（003）、
--    事件信封（003）。
-- ----------------------------------------------------------------------------

ALTER TABLE experiment
  ADD COLUMN priority text NOT NULL DEFAULT 'normal'
    CHECK (priority IN ('normal', 'high'));

COMMENT ON COLUMN experiment.priority IS
  'B04 契约 createExperiment.priority；001 漏列，004 补齐（R3.4）。';

-- ----------------------------------------------------------------------------
-- 1. experiment_state_log：九态迁移日志（append-only，§6.1 + B04 契约）
-- ----------------------------------------------------------------------------

CREATE TABLE experiment_state_log (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES tenant(id),
  experiment_id  uuid NOT NULL REFERENCES experiment(id),
  from_state     experiment_state NOT NULL,   -- 创建记录 from=to=RECOMMENDED
  to_state       experiment_state NOT NULL,
  actor          text NOT NULL,               -- 操作者（用户或服务账号，§8.3）
  reason         text,                        -- REJECTED/CANCELLED 必填原因
  logged_at      timestamptz NOT NULL DEFAULT now(),
  created_at     timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE experiment_state_log IS
  '实验九态迁移日志（B04 契约 ExperimentView.state_log 口径）。追加写：'
  '状态日志是审计数据，不删不改；白名单合法性由 experiment_transition_guard'
  ' 与应用服务 experiment/machine.py 双侧强制。';

CREATE INDEX idx_experiment_state_log_exp
  ON experiment_state_log (tenant_id, experiment_id, logged_at);

CREATE TRIGGER experiment_state_log_append_only
  BEFORE UPDATE OR DELETE ON experiment_state_log
  FOR EACH ROW EXECUTE FUNCTION app.reject_mutation();

-- ----------------------------------------------------------------------------
-- 2. RLS：与 001/003 同构的租户隔离（§18.3）
-- ----------------------------------------------------------------------------

ALTER TABLE experiment_state_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE experiment_state_log FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON experiment_state_log
  USING (tenant_id = app.current_tenant())
  WITH CHECK (tenant_id = app.current_tenant());

-- ----------------------------------------------------------------------------
-- 3. 授权：追加写表最小权限（SELECT + INSERT，无 UPDATE/DELETE）
--    注意：001 的 ALTER DEFAULT PRIVILEGES 会给新表自动带上
--    SELECT/INSERT/UPDATE/DELETE，显式 GRANT 压不掉默认授权，必须显式
--    REVOKE 才能真正最小化——执行验证（L3）揪出的真实缺陷。
-- ----------------------------------------------------------------------------

GRANT SELECT ON experiment_state_log TO adhe_app_ro, adhe_ml_training;
GRANT SELECT, INSERT ON experiment_state_log TO adhe_app_rw;
REVOKE UPDATE, DELETE ON experiment_state_log FROM adhe_app_rw;

COMMIT;
