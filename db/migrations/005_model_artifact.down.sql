-- ============================================================================
-- 005_model_artifact.down.sql —— 回滚：先撤销授权与 RLS 再删表
-- （顺序教训：REVOKE 必须在 DROP SCHEMA/TABLE 之前，授权对象不存在时
--   down 会中途失败。同 001/003/004 down 模式。）
-- ============================================================================

BEGIN;

REVOKE SELECT, INSERT, UPDATE, DELETE ON model_artifact
  FROM adhe_app_rw, adhe_app_ro, adhe_ml_training;

DROP POLICY IF EXISTS tenant_isolation ON model_artifact;
ALTER TABLE model_artifact FORCE ROW LEVEL SECURITY;
ALTER TABLE model_artifact DISABLE ROW LEVEL SECURITY;

DROP TABLE IF EXISTS model_artifact;

COMMIT;
