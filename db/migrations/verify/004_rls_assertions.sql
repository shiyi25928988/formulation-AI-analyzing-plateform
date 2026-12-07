-- ============================================================================
-- 004 迁移执行验证 —— K RLS 隔离 + L 角色权限（R3.4）
--
-- 用法（须在 004_assertions.sql 之后执行，夹具已就位）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/004_rls_assertions.sql
--
-- 关键前提同 003_rls_assertions.sql：superuser 绕过 RLS，必须 SET ROLE
-- 到非超管组角色。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== K. RLS 隔离（以 adhe_app_rw 身份） =='

SET ROLE adhe_app_rw;

-- K1 未设租户上下文：读不到任何状态日志
SET app.tenant_id = '';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM experiment_state_log;
  IF n <> 0 THEN
    RAISE EXCEPTION 'K1 FAIL: 未设租户上下文却读到 % 行', n;
  END IF;
  RAISE NOTICE 'K1 PASS: 未设 app.tenant_id 时读不到状态日志';
END $$;

-- K2 租户 A 上下文：看得到 A 的日志，B 零泄漏
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE
  n    int;
  leak int;
BEGIN
  SELECT count(*) INTO n FROM experiment_state_log;
  IF n = 0 THEN
    RAISE EXCEPTION 'K2 FAIL: 租户 A 上下文读不到自己的状态日志';
  END IF;
  SELECT count(*) INTO leak FROM experiment_state_log
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b';
  IF leak <> 0 THEN
    RAISE EXCEPTION 'K2 FAIL: 租户 A 读到租户 B 的 % 条状态日志', leak;
  END IF;
  RAISE NOTICE 'K2 PASS: 租户 A 只见自身状态日志（% 行），B 零泄漏', n;
END $$;

-- K3 跨租户写入被 WITH CHECK 拒绝
DO $$
BEGIN
  BEGIN
    INSERT INTO experiment_state_log
      (tenant_id, experiment_id, from_state, to_state, actor)
    SELECT '00000000-0000-4000-8000-00000000000b', id,
           'RECOMMENDED', 'REVIEWED', 'cross-tenant'
      FROM experiment LIMIT 1;
    RAISE EXCEPTION 'K3 FAIL: 跨租户写入未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'K3 PASS: 跨租户 INSERT 被 RLS WITH CHECK 拒绝';
END $$;

\echo '== L. 角色权限（追加写表最小授权） =='

RESET ROLE;

-- L1 adhe_ml_training 只读：SELECT 可用，INSERT 必须被拒
SET ROLE adhe_ml_training;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM experiment_state_log;
  IF n = 0 THEN
    RAISE EXCEPTION 'L1 FAIL: adhe_ml_training 读不到状态日志';
  END IF;
  RAISE NOTICE 'L1 PASS: adhe_ml_training 可读状态日志（% 行）', n;
END $$;

DO $$
DECLARE eid uuid;
BEGIN
  SELECT id INTO eid FROM experiment LIMIT 1;
  BEGIN
    INSERT INTO experiment_state_log
      (tenant_id, experiment_id, from_state, to_state, actor)
    VALUES ('00000000-0000-4000-8000-00000000000a', eid,
            'RECOMMENDED', 'REVIEWED', 'ml-training');
    RAISE EXCEPTION 'L1 FAIL: adhe_ml_training 写入未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'L1 PASS: adhe_ml_training 写入被拒（只读角色）';
END $$;

-- L2 adhe_app_ro 只读：UPDATE 必须被拒
RESET ROLE;
SET ROLE adhe_app_ro;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
BEGIN
  BEGIN
    UPDATE experiment_state_log SET actor = 'tampered';
    RAISE EXCEPTION 'L2 FAIL: adhe_app_ro UPDATE 未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'L2 PASS: adhe_app_ro UPDATE 被拒（只读角色）';
END $$;

-- L3 adhe_app_rw 也无 UPDATE/DELETE：追加写表最小授权（SELECT+INSERT），
--    权限缺失直接 insufficient_privilege，比触发器异常更早暴露误用。
RESET ROLE;
SET ROLE adhe_app_rw;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
BEGIN
  BEGIN
    UPDATE experiment_state_log SET actor = 'tampered';
    RAISE EXCEPTION 'L3 FAIL: adhe_app_rw UPDATE 未被拒（应无该权限）';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;

  BEGIN
    DELETE FROM experiment_state_log;
    RAISE EXCEPTION 'L3 FAIL: adhe_app_rw DELETE 未被拒（应无该权限）';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'L3 PASS: adhe_app_rw 无 UPDATE/DELETE（追加写最小授权生效）';
END $$;

RESET ROLE;
