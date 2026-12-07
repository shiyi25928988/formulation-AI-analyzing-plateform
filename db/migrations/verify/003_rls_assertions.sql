-- ============================================================================
-- 003 迁移执行验证 —— G RLS 隔离 + H 角色权限（R3.3）
--
-- 用法（须在 003_assertions.sql 之后执行，夹具已就位）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/003_rls_assertions.sql
--
-- 关键前提与 001_002_rls_assertions.sql 一致：**superuser 绕过 RLS**，必须
-- SET ROLE 到非超管组角色；SET ROLE / SET app.tenant_id 放 psql 顶层
-- （plpgsql 子事务回滚会撤销块内的 SET）。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== G. RLS 隔离（以 adhe_app_rw 身份） =='

SET ROLE adhe_app_rw;

-- G1 未设租户上下文：四张新表均读不到任何行
SET app.tenant_id = '';
DO $$
DECLARE
  n int;
  leak text := '';
BEGIN
  SELECT count(*) INTO n FROM domain_event;
  IF n <> 0 THEN leak := leak || format(' domain_event=%s', n); END IF;
  SELECT count(*) INTO n FROM domain_event_chain_head;
  IF n <> 0 THEN leak := leak || format(' chain_head=%s', n); END IF;
  SELECT count(*) INTO n FROM qc_reject;
  IF n <> 0 THEN leak := leak || format(' qc_reject=%s', n); END IF;
  SELECT count(*) INTO n FROM qc_review_queue;
  IF n <> 0 THEN leak := leak || format(' qc_review_queue=%s', n); END IF;
  IF leak <> '' THEN
    RAISE EXCEPTION 'G1 FAIL: 未设租户上下文却读到行：%', leak;
  END IF;
  RAISE NOTICE 'G1 PASS: 未设 app.tenant_id 时四张新表均读不到行';
END $$;

-- G2 租户 A 上下文：只看得到 A 的事件与阻断行，看不到 B
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE
  n_ev  int;
  n_rej int;
  leak  int;
BEGIN
  SELECT count(*) INTO n_ev FROM domain_event;
  SELECT count(*) INTO n_rej FROM qc_reject;
  IF n_ev = 0 OR n_rej = 0 THEN
    RAISE EXCEPTION 'G2 FAIL: 租户 A 上下文读不到自己的数据（event=% reject=%）',
                    n_ev, n_rej;
  END IF;

  SELECT count(*) INTO leak FROM domain_event
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b';
  IF leak <> 0 THEN
    RAISE EXCEPTION 'G2 FAIL: 租户 A 读到租户 B 的 % 条事件', leak;
  END IF;
  RAISE NOTICE 'G2 PASS: 租户 A 只见自身数据（event=% reject=%），B 零泄漏',
               n_ev, n_rej;
END $$;

-- G3 跨租户写入被 WITH CHECK 拒绝
DO $$
BEGIN
  BEGIN
    INSERT INTO qc_reject (tenant_id, import_batch_id, line_no, raw_row,
                           reason_codes, qc_report_ref, rule_set_version)
    VALUES ('00000000-0000-4000-8000-00000000000b', 'IMP-X', 1,
            '{}'::jsonb, ARRAY['R-03'], 'IMP-X', 'QC-x');
    RAISE EXCEPTION 'G3 FAIL: 跨租户写入未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'G3 PASS: 跨租户 INSERT 被 RLS WITH CHECK 拒绝';
END $$;

-- G4 租户 B 上下文：只看得到 B 的那条事件
SET app.tenant_id = '00000000-0000-4000-8000-00000000000b';
DO $$
DECLARE
  n    int;
  leak int;
BEGIN
  SELECT count(*) INTO n FROM domain_event;
  IF n <> 1 THEN
    RAISE EXCEPTION 'G4 FAIL: 租户 B 期望 1 条事件，实际 %', n;
  END IF;
  SELECT count(*) INTO leak FROM qc_reject;
  IF leak <> 0 THEN
    RAISE EXCEPTION 'G4 FAIL: 租户 B 读到 % 条租户 A 的阻断行', leak;
  END IF;
  RAISE NOTICE 'G4 PASS: 租户 B 只见自身 1 条事件，A 的阻断行零泄漏';
END $$;

\echo '== H. 角色权限 =='

RESET ROLE;

-- H1 adhe_ml_training 对四张新表只读：SELECT 可用，INSERT 必须被拒
--    （§18.3 红线：离线训练角色不得写库、不得绕过 RLS）
SET ROLE adhe_ml_training;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM domain_event;
  IF n = 0 THEN
    RAISE EXCEPTION 'H1 FAIL: adhe_ml_training 读不到事件（SELECT 权限缺失）';
  END IF;
  RAISE NOTICE 'H1 PASS: adhe_ml_training 可读 domain_event（% 行）', n;
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO qc_reject (tenant_id, import_batch_id, line_no, raw_row,
                           reason_codes, qc_report_ref, rule_set_version)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'IMP-ML', 1,
            '{}'::jsonb, ARRAY['R-03'], 'IMP-ML', 'QC-ml');
    RAISE EXCEPTION 'H1 FAIL: adhe_ml_training 写入未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'H1 PASS: adhe_ml_training 写入被拒（只读角色）';
END $$;

-- H2 adhe_app_ro 只读：UPDATE 必须被拒
SET ROLE adhe_app_ro;
DO $$
BEGIN
  BEGIN
    UPDATE qc_review_queue SET status = 'dismissed';
    RAISE EXCEPTION 'H2 FAIL: adhe_app_ro UPDATE 未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    NULL;
  END;
  RAISE NOTICE 'H2 PASS: adhe_app_ro UPDATE 被拒（只读角色）';
END $$;

RESET ROLE;
