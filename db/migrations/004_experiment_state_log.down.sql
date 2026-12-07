-- ============================================================================
-- 004_experiment_state_log.down.sql —— 回滚（与 up 逆序；RLS 随表撤销）
-- ============================================================================

BEGIN;

DROP TRIGGER IF EXISTS experiment_state_log_append_only ON experiment_state_log;
DROP TABLE IF EXISTS experiment_state_log;

COMMIT;
