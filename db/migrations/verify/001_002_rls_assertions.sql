-- ============================================================================
-- 001/002 迁移执行验证 —— C RLS 隔离 + D 角色权限（保留项 2 / B01 DoD 补跑）
--
-- 用法（须在 001_002_assertions.sql 之后执行，夹具已就位）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/001_002_rls_assertions.sql
--
-- 关键前提：**superuser 绕过 RLS**，因此本文件必须以 SET ROLE 切到非超管组角色
-- 后再断言；SET ROLE / SET app.tenant_id 一律放在 psql 顶层——plpgsql 子事务回滚
-- 会撤销块内的 SET，跨断言的上下文必须落在块外。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== C. RLS 隔离（以 adhe_app_rw 身份） =='

SET ROLE adhe_app_rw;

-- C1 未设置 app.tenant_id：RLS 拒绝一切行（§18.3）
SET app.tenant_id = '';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM project;
  IF n <> 0 THEN
    RAISE EXCEPTION 'C1 FAIL: 未设租户上下文却读到 % 行', n;
  END IF;
  RAISE NOTICE 'C1 PASS: 未设 app.tenant_id 时读不到任何行';
END $$;

-- C2 租户 A 上下文：只看得到 A 的项目，看不到 B
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE
  n int;
  leak int;
BEGIN
  SELECT count(*) INTO n FROM project;
  IF n <> 1 THEN
    RAISE EXCEPTION 'C2 FAIL: 租户 A 上下文期望 1 行，实际 %', n;
  END IF;

  SELECT count(*) INTO leak FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b';
  IF leak <> 0 THEN
    RAISE EXCEPTION 'C2 FAIL: 租户 A 上下文读到了租户 B 的 % 行', leak;
  END IF;
  RAISE NOTICE 'C2 PASS: 租户 A 上下文只读到 A 的行';
END $$;

-- C3 跨租户写入被 WITH CHECK 拒绝
DO $$
DECLARE err text;
BEGIN
  BEGIN
    INSERT INTO project (tenant_id, code, name)
    VALUES ('00000000-0000-4000-8000-00000000000b', 'P-VERIFY-CROSS', '跨租户写入');
    RAISE EXCEPTION 'C3 FAIL: 跨租户 INSERT 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%row-level security%' THEN
      RAISE EXCEPTION 'C3 FAIL: 拒绝原因不是 RLS：%', err;
    END IF;
  END;
  RAISE NOTICE 'C3 PASS: 跨租户 INSERT 被 RLS WITH CHECK 拒绝';
END $$;

-- C4 切换到租户 B 上下文：可见性随之切换
SET app.tenant_id = '00000000-0000-4000-8000-00000000000b';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM project;
  IF n <> 1 THEN
    RAISE EXCEPTION 'C4 FAIL: 租户 B 上下文期望 1 行，实际 %', n;
  END IF;
  RAISE NOTICE 'C4 PASS: 切换上下文后可见性随之切换';
END $$;

-- C5 audit_event 只追加策略：读隔离生效，且仅 SELECT/INSERT 两条策略
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE
  n int;
  pols text;
BEGIN
  SELECT count(*) INTO n FROM audit_event;
  IF n = 0 THEN
    RAISE EXCEPTION 'C5 FAIL: 租户 A 上下文读不到自己写入的审计事件';
  END IF;

  SELECT count(*) INTO n FROM audit_event
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b';
  IF n <> 0 THEN
    RAISE EXCEPTION 'C5 FAIL: 审计事件跨租户泄漏 % 行', n;
  END IF;

  SELECT string_agg(policyname, ',' ORDER BY policyname) INTO pols
    FROM pg_policies WHERE tablename = 'audit_event';
  IF pols IS DISTINCT FROM 'tenant_isolation_insert,tenant_isolation_read' THEN
    RAISE EXCEPTION 'C5 FAIL: audit_event 策略集合不符：%', pols;
  END IF;
  RAISE NOTICE 'C5 PASS: audit_event 读隔离生效，仅 SELECT/INSERT 策略（无 UPDATE/DELETE）';
END $$;

-- C6 追加写表在 RLS 下仍不可改（两重防线叠加）
DO $$
DECLARE err text;
BEGIN
  BEGIN
    UPDATE formula_version SET change_reason = 'mutate';
    RAISE EXCEPTION 'C6 FAIL: formula_version UPDATE 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%append-only%' THEN
      RAISE EXCEPTION 'C6 FAIL: 拒绝原因不是 append-only：%', err;
    END IF;
  END;
  RAISE NOTICE 'C6 PASS: 追加写触发器在 RLS 角色下同样生效';
END $$;

\echo '== D. 角色权限 =='

RESET ROLE;
SET ROLE adhe_ml_training;

-- D1 adhe_ml_training 只读：写入必须被拒（§18.3 离线链路红线）
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE err text;
BEGIN
  BEGIN
    INSERT INTO project (tenant_id, code, name)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'P-VERIFY-ML', '训练角色越权写');
    RAISE EXCEPTION 'D1 FAIL: adhe_ml_training 写入未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%permission denied%' THEN
      RAISE EXCEPTION 'D1 FAIL: 拒绝原因不是权限：%', err;
    END IF;
  END;
  RAISE NOTICE 'D1 PASS: adhe_ml_training 写入被拒（只读）';
END $$;

-- D2 adhe_ml_training 读取仍受 RLS 约束（不能绕过租户隔离）
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM project;
  IF n <> 1 THEN
    RAISE EXCEPTION 'D2 FAIL: 训练角色在租户 A 上下文期望 1 行，实际 %', n;
  END IF;
  RAISE NOTICE 'D2 PASS: adhe_ml_training 在租户 A 上下文读到 1 行';
END $$;

SET app.tenant_id = '';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM project;
  IF n <> 0 THEN
    RAISE EXCEPTION 'D2 FAIL: 训练角色无上下文却读到 % 行', n;
  END IF;
  RAISE NOTICE 'D2 PASS: adhe_ml_training 无上下文时读不到任何行（RLS 未被绕过）';
END $$;

RESET ROLE;
SET ROLE adhe_app_ro;

-- D3 adhe_app_ro 只读：写入被拒
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE err text;
BEGIN
  BEGIN
    INSERT INTO project (tenant_id, code, name)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'P-VERIFY-RO', '只读角色越权写');
    RAISE EXCEPTION 'D3 FAIL: adhe_app_ro 写入未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%permission denied%' THEN
      RAISE EXCEPTION 'D3 FAIL: 拒绝原因不是权限：%', err;
    END IF;
  END;
  RAISE NOTICE 'D3 PASS: adhe_app_ro 写入被拒（只读）';
END $$;

RESET ROLE;
SET ROLE adhe_app_rw;

-- D4 adhe_app_rw 同租户内可写
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  INSERT INTO project (tenant_id, code, name)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'P-VERIFY-RW', '读写角色正常写');

  SELECT count(*) INTO n FROM project WHERE code = 'P-VERIFY-RW';
  IF n <> 1 THEN
    RAISE EXCEPTION 'D4 FAIL: adhe_app_rw 写入未生效';
  END IF;
  RAISE NOTICE 'D4 PASS: adhe_app_rw 同租户内可写';
END $$;

RESET ROLE;

\echo ''
\echo 'ASSERTIONS C+D PASSED'
