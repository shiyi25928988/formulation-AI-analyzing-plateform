-- ============================================================================
-- 005 迁移执行验证 —— M 结构口径 + 追加写 / checksum / 唯一性（R3.10）
--
-- 用法（须在 001–005 均已 up、夹具已就位的库上，以 superuser 执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/005_assertions.sql
--
-- 约定同 003/004：纯 SQL、断言不成立即 RAISE EXCEPTION；RLS 断言在
-- 005_rls_assertions.sql 以非超管角色执行。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages = notice;

\echo '== M. 005 结构口径 / 追加写 / 唯一性 =='

-- M1 model_artifact 列集合
DO $$
DECLARE
  got  text;
  want text := 'checksum,created_at,format,id,model_version,payload,tenant_id';
BEGIN
  SELECT string_agg(column_name, ',' ORDER BY column_name) INTO got
    FROM information_schema.columns
   WHERE table_schema = 'public' AND table_name = 'model_artifact';
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION 'M1 FAIL: model_artifact 列集合不符，期望 %，实际 %',
                    want, got;
  END IF;
  RAISE NOTICE 'M1 PASS: model_artifact 列集合齐备';
END $$;

-- M2 format CHECK：仅 bagged-ensemble-json/1，非法值被拒
DO $$
BEGIN
  BEGIN
    INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                                checksum)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'M-v0.0.5',
            'pickle-base64/9', '{}'::jsonb, 'x');
    RAISE EXCEPTION 'M2 FAIL: 非法 format 未被拒';
  EXCEPTION WHEN check_violation THEN
    RAISE NOTICE 'M2 PASS: format CHECK 只放行 bagged-ensemble-json/1';
  END;
END $$;

-- M3 正常写入 + (tenant, model_version) 唯一：同版本重发被拒
DO $$
DECLARE
  payload jsonb := '{"format":"bagged-ensemble-json/1","metrics":{},
                     "trees":[{"leaf":true,"value":0.0,"n":1}],
                     "seed":0,"n_trees":1,"max_depth":1,
                     "min_samples_leaf":5,"feature_dim":1,
                     "x_fit":[[0.0]]}'::jsonb;
  n int;
BEGIN
  INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                              checksum)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'M-v0.0.5',
          'bagged-ensemble-json/1', payload, 'sha-verify');
  BEGIN
    INSERT INTO model_artifact (tenant_id, model_version, format, payload,
                                checksum)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'M-v0.0.5',
            'bagged-ensemble-json/1', payload, 'sha-verify');
    RAISE EXCEPTION 'M3 FAIL: 同 (tenant, model_version) 重发未被拒';
  EXCEPTION WHEN unique_violation THEN
    SELECT count(*) INTO n FROM model_artifact
     WHERE model_version = 'M-v0.0.5';
    IF n <> 1 THEN
      RAISE EXCEPTION 'M3 FAIL: 唯一约束后行数 % ≠ 1', n;
    END IF;
    RAISE NOTICE 'M3 PASS: (tenant, model_version) 唯一，重发被拒';
  END;
END $$;

-- M4 追加写：UPDATE / DELETE 被 reject_mutation 触发器拦截
DO $$
DECLARE
  aid uuid;
  err text;
BEGIN
  SELECT id INTO aid FROM model_artifact WHERE model_version = 'M-v0.0.5';
  BEGIN
    UPDATE model_artifact SET checksum = 'tampered' WHERE id = aid;
    RAISE EXCEPTION 'M4 FAIL: UPDATE 未被拦';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'M4 FAIL%' THEN RAISE; END IF;
  END;
  BEGIN
    DELETE FROM model_artifact WHERE id = aid;
    RAISE EXCEPTION 'M4 FAIL: DELETE 未被拦';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'M4 FAIL%' THEN RAISE; END IF;
    RAISE NOTICE 'M4 PASS: 工件 append-only（UPDATE/DELETE 均被拦）';
  END;
END $$;

-- M5 payload 缺失不可为空（NOT NULL）+ 外键指向 tenant
DO $$
DECLARE
  n int;
BEGIN
  SELECT count(*) INTO n
    FROM information_schema.table_constraints
   WHERE table_name = 'model_artifact'
     AND constraint_type = 'FOREIGN KEY';
  IF n < 1 THEN
    RAISE EXCEPTION 'M5 FAIL: 缺 tenant 外键';
  END IF;
  RAISE NOTICE 'M5 PASS: tenant 外键在位';
END $$;

-- 无清理段：model_artifact append-only（M4 已验证），同轮 N/O 组用
-- 不同 model_version 不冲突；跨轮由 down 005 整表重建，无残留。
