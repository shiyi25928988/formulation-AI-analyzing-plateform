-- ============================================================================
-- 004 迁移执行验证 —— I 结构口径 + 追加写 / 枚举 / 外键（R3.4）
--
-- 用法（须在 001+002+003+004 均已 up、且 001_002_assertions.sql 已跑过夹具
-- 的库上，以 superuser 执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/004_assertions.sql
--
-- 约定同 003_assertions.sql：纯 SQL、断言不成立即 RAISE EXCEPTION、
-- 夹具复用 T-VERIFY-A / E-VERIFY-1 / E-VERIFY-2。
-- RLS 断言在 004_rls_assertions.sql 以非超管角色执行。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== I. 004 结构口径 =='

-- I1 experiment_state_log 列集合（logged_at 非 at——AT 是 PG 保留字）
DO $$
DECLARE
  got  text;
  want text := 'actor,created_at,experiment_id,from_state,id,logged_at,'
            || 'reason,tenant_id,to_state';
BEGIN
  SELECT string_agg(column_name, ',' ORDER BY column_name) INTO got
    FROM information_schema.columns
   WHERE table_schema = 'public' AND table_name = 'experiment_state_log';
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION 'I1 FAIL: experiment_state_log 列集合不符，期望 %，实际 %',
                    want, got;
  END IF;
  RAISE NOTICE 'I1 PASS: experiment_state_log 列集合齐备（logged_at 规避保留字）';
END $$;

-- I2 experiment 补列 priority：normal/high 枚举，非法值被拒
DO $$
DECLARE
  eid uuid;
  err text;
BEGIN
  SELECT id INTO eid FROM experiment WHERE code = 'E-VERIFY-2';

  UPDATE experiment SET priority = 'high' WHERE id = eid;
  IF (SELECT priority FROM experiment WHERE id = eid) <> 'high' THEN
    RAISE EXCEPTION 'I2 FAIL: priority 写入未生效';
  END IF;
  UPDATE experiment SET priority = 'normal' WHERE id = eid;

  BEGIN
    UPDATE experiment SET priority = 'urgent' WHERE id = eid;
    RAISE EXCEPTION 'I2 FAIL: 非法 priority 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  RAISE NOTICE 'I2 PASS: experiment.priority 补列生效（normal/high 枚举）';
END $$;

-- I3 触发器：004 追加写守卫齐备（排除分区克隆）
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n
    FROM pg_trigger t
    JOIN pg_class c ON c.oid = t.tgrelid
    JOIN pg_namespace ns ON ns.oid = c.relnamespace
   WHERE NOT t.tgisinternal AND ns.nspname = 'public'
     AND t.tgname = 'experiment_state_log_append_only';
  IF n <> 1 THEN
    RAISE EXCEPTION 'I3 FAIL: 期望 1 个 004 触发器，实际 %', n;
  END IF;
  RAISE NOTICE 'I3 PASS: experiment_state_log 追加写守卫齐备';
END $$;

\echo '== J. 状态日志写入 / 追加写 / 约束 =='

-- J1 状态日志可写入完整迁移记录（枚举 + actor + reason）
DO $$
DECLARE
  eid uuid;
  lid uuid;
BEGIN
  SELECT id INTO eid FROM experiment WHERE code = 'E-VERIFY-1';
  INSERT INTO experiment_state_log
    (tenant_id, experiment_id, from_state, to_state, actor, reason)
  VALUES ('00000000-0000-4000-8000-00000000000a', eid,
          'QC_PENDING', 'ACCEPTED', 'verify', NULL)
  RETURNING id INTO lid;
  IF lid IS NULL THEN
    RAISE EXCEPTION 'J1 FAIL: 状态日志插入未返回 id';
  END IF;
  RAISE NOTICE 'J1 PASS: 状态日志可写入完整迁移记录';
END $$;

-- J2 追加写：UPDATE / DELETE 均必须被拒（状态日志是审计数据）
DO $$
DECLARE
  lid uuid;
  err text;
BEGIN
  SELECT id INTO lid FROM experiment_state_log
   WHERE actor = 'verify' LIMIT 1;

  BEGIN
    UPDATE experiment_state_log SET actor = 'tampered' WHERE id = lid;
    RAISE EXCEPTION 'J2 FAIL: experiment_state_log UPDATE 未被拒';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'J2 FAIL%' THEN RAISE; END IF;
  END;

  BEGIN
    DELETE FROM experiment_state_log WHERE id = lid;
    RAISE EXCEPTION 'J2 FAIL: experiment_state_log DELETE 未被拒';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'J2 FAIL%' THEN RAISE; END IF;
  END;

  RAISE NOTICE 'J2 PASS: experiment_state_log 追加写（UPDATE/DELETE 均被拒）';
END $$;

-- J3 from_state/to_state 是枚举：非法状态名被拒（invalid_text_representation）
DO $$
DECLARE
  eid uuid;
BEGIN
  SELECT id INTO eid FROM experiment WHERE code = 'E-VERIFY-2';
  BEGIN
    INSERT INTO experiment_state_log
      (tenant_id, experiment_id, from_state, to_state, actor)
    VALUES ('00000000-0000-4000-8000-00000000000a', eid,
            'FOO', 'REVIEWED', 'verify');
    RAISE EXCEPTION 'J3 FAIL: 非法状态名未被拒';
  EXCEPTION WHEN invalid_text_representation THEN
    NULL;
  END;
  RAISE NOTICE 'J3 PASS: from_state/to_state 受 experiment_state 枚举约束';
END $$;

-- J4 外键：experiment 不存在的状态日志被拒
DO $$
BEGIN
  BEGIN
    INSERT INTO experiment_state_log
      (tenant_id, experiment_id, from_state, to_state, actor)
    VALUES ('00000000-0000-4000-8000-00000000000a',
            '99999999-9999-4999-8999-999999999999',
            'RECOMMENDED', 'REVIEWED', 'verify');
    RAISE EXCEPTION 'J4 FAIL: 孤儿状态日志未被拒';
  EXCEPTION WHEN foreign_key_violation THEN
    NULL;
  END;
  RAISE NOTICE 'J4 PASS: experiment_id 外键生效（不存在即拒）';
END $$;
