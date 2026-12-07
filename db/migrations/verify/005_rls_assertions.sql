-- ============================================================================
-- 005 迁移执行验证 —— N RLS 隔离 + 角色权限（R3.10）
--
-- 用法（须在 005_assertions.sql 之后执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/005_rls_assertions.sql
--
-- 关键前提同 003/004：superuser 绕过 RLS，必须 SET ROLE 到非超管组角色。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages = notice;

\echo '== N. RLS 隔离（以 adhe_app_rw 身份） =='

SET ROLE adhe_app_rw;

-- N1 未设租户上下文：读不到任何工件
SET app.tenant_id = '';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM model_artifact;
  IF n <> 0 THEN
    RAISE EXCEPTION 'N1 FAIL: 未设租户上下文却读到 % 行', n;
  END IF;
  RAISE NOTICE 'N1 PASS: 未设 app.tenant_id 时读不到模型工件';
END $$;

-- N2 租户 A 上下文：写自己的工件可见；跨租户写入被 WITH CHECK 拒绝
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                              checksum)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'M-v0.0.6',
          'bagged-ensemble-json/1',
          '{"format":"bagged-ensemble-json/1"}'::jsonb, 'sha-n2');
  SELECT count(*) INTO n FROM model_artifact
   WHERE model_version = 'M-v0.0.6';
  IF n <> 1 THEN
    RAISE EXCEPTION 'N2 FAIL: 租户 A 写入后读不到（n=%）', n;
  END IF;
  RAISE NOTICE 'N2 PASS: 租户 A 写读一致';
END $$;

DO $$
BEGIN
  BEGIN
    INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                                checksum)
    VALUES ('00000000-0000-4000-8000-00000000000b', 'M-v0.0.7',
            'bagged-ensemble-json/1', '{}'::jsonb, 'x');
    RAISE EXCEPTION 'N3 FAIL: 跨租户写入未被拒';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'N3 PASS: 跨租户写入被 WITH CHECK 拒绝';
  END;
END $$;

\echo '== O. 角色权限（最小授权 + 显式 REVOKE 默认权限） =='

-- O1 adhe_app_ro 只读：SELECT 可以，INSERT 拒绝
SET ROLE adhe_app_ro;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM model_artifact;
  IF n < 1 THEN
    RAISE EXCEPTION 'O1 FAIL: adhe_app_ro 读不到工件';
  END IF;
  RAISE NOTICE 'O1 PASS: adhe_app_ro 可读工件（% 行）', n;
END $$;
DO $$
BEGIN
  BEGIN
    INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                                checksum)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'M-v0.0.8',
            'bagged-ensemble-json/1', '{}'::jsonb, 'x');
    RAISE EXCEPTION 'O2 FAIL: adhe_app_ro 竟可写工件';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'O2 PASS: adhe_app_ro 无 INSERT 权限';
  END;
END $$;

-- O3 adhe_ml_training 只读
RESET ROLE;
SET ROLE adhe_ml_training;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM model_artifact;
  IF n < 1 THEN
    RAISE EXCEPTION 'O3 FAIL: adhe_ml_training 读不到工件';
  END IF;
  RAISE NOTICE 'O3 PASS: adhe_ml_training 可读工件';
END $$;

-- O4 adhe_app_rw：SELECT+INSERT 可以，UPDATE/DELETE 被 005 显式 REVOKE 拒绝
-- （ALTER DEFAULT PRIVILEGES 教训：仅 GRANT 压不掉默认授权）
RESET ROLE;
SET ROLE adhe_app_rw;
SET app.tenant_id = '00000000-0000-4000-8000-00000000000a';
DO $$
BEGIN
  BEGIN
    UPDATE model_artifact SET checksum = 'x'
     WHERE model_version = 'M-v0.0.6';
    RAISE EXCEPTION 'O4 FAIL: adhe_app_rw 竟可 UPDATE 工件';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'O4 PASS: adhe_app_rw 无 UPDATE 权限（显式 REVOKE 生效）';
  END;
END $$;
DO $$
BEGIN
  BEGIN
    DELETE FROM model_artifact WHERE model_version = 'M-v0.0.6';
    RAISE EXCEPTION 'O5 FAIL: adhe_app_rw 竟可 DELETE 工件';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'O5 PASS: adhe_app_rw 无 DELETE 权限';
  END;
END $$;

RESET ROLE;

-- 无清理段：model_artifact append-only（O4/O5 已验证 RW 无 UPDATE/DELETE，
-- superuser 同样被 reject_mutation 拦截）；跨轮由 down 005 整表重建。
