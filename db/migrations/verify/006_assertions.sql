-- ============================================================================
-- 006 迁移执行验证 —— P 组：batch_code 结构口径 / 唯一性 / 批次采纳回写
-- （R3.13：recommendation 批次语义对齐落表）
--
-- 用法（须在 001–006 均已 up、夹具已就位的库上，以 superuser 执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/006_assertions.sql
--
-- 约定同 003–005：纯 SQL、断言不成立即 RAISE EXCEPTION。
-- 夹具：tenant A = 00000000-0000-4000-8000-00000000000a（P-VERIFY-A），
-- tenant B = 00000000-0000-4000-8000-00000000000b（P-VERIFY-B），全合成占位。
-- dataset_snapshot 为 append-only（不可清理），夹具用 ON CONFLICT 幂等复用；
-- recommendation / doe_design 为普通表，测试行按 batch_code 前缀清理。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages = notice;

\echo '== P. 006 batch_code 结构口径 / 唯一性 / 采纳回写 =='

-- P0 清理上一轮测试行（recommendation 非 append-only，可清理）
DELETE FROM recommendation WHERE batch_code LIKE 'RB-VERIFY-%';
DELETE FROM doe_design WHERE code LIKE 'DOE-VERIFY-P%';

-- P1 batch_code 列存在且 NOT NULL
DO $$
DECLARE
  nullable text;
BEGIN
  SELECT is_nullable INTO nullable
    FROM information_schema.columns
   WHERE table_schema = 'public' AND table_name = 'recommendation'
     AND column_name = 'batch_code';
  IF nullable IS DISTINCT FROM 'NO' THEN
    RAISE EXCEPTION 'P1 FAIL: batch_code 列缺失或可空（is_nullable=%）', nullable;
  END IF;
  RAISE NOTICE 'P1 PASS: batch_code NOT NULL 在位';
END $$;

-- P2 唯一索引在位
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_indexes
                  WHERE indexname = 'uq_recommendation_batch_code') THEN
    RAISE EXCEPTION 'P2 FAIL: uq_recommendation_batch_code 索引不存在';
  END IF;
  RAISE NOTICE 'P2 PASS: (tenant_id, batch_code) 唯一索引在位';
END $$;

-- P3 夹具：快照（append-only：DO NOTHING 幂等，不可 UPDATE——005 教训）
--       + DOE 批次行（普通表，P0 已清理，直接插）
INSERT INTO dataset_snapshot (tenant_id, code, scope_json, storage_ref,
                              row_count, content_hash, created_by)
VALUES ('00000000-0000-4000-8000-00000000000a', 'SNP-VERIFY-P',
        '{"verify": true}'::jsonb, 'minio://verify/snp-p.json', 0,
        'sha256:0000000000000000000000000000000000000000000000000000000000000000',
        'verify')
ON CONFLICT (tenant_id, code) DO NOTHING;

INSERT INTO doe_design (tenant_id, project_id, code, method, params_json)
SELECT '00000000-0000-4000-8000-00000000000a', p.id, 'DOE-VERIFY-P',
       'verify-pool', '{"candidates": []}'::jsonb
  FROM project p
 WHERE p.tenant_id = '00000000-0000-4000-8000-00000000000a'
   AND p.code = 'P-VERIFY-A';

-- P4 正常写入：batch_code 落契约批次标识，state 默认 proposed
DO $$
DECLARE
  proj uuid; doe uuid; snap uuid; rec uuid;
BEGIN
  SELECT id INTO proj FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'P-VERIFY-A';
  SELECT id INTO doe FROM doe_design
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'DOE-VERIFY-P';
  SELECT id INTO snap FROM dataset_snapshot
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'SNP-VERIFY-P';

  INSERT INTO recommendation (tenant_id, project_id, batch_id, batch_code,
                              candidates_json, scores_json, model_version,
                              constraint_set_version, input_snapshot_id)
  VALUES ('00000000-0000-4000-8000-00000000000a', proj, doe,
          'RB-VERIFY-P-0001', '[{"candidate_id": "c1"}]'::jsonb,
          '{"expected_gain": {"c1": 0.5}}'::jsonb, 'M-v1.0.0',
          'rules:default', snap)
  RETURNING id INTO rec;

  IF (SELECT state FROM recommendation WHERE id = rec)
      IS DISTINCT FROM 'proposed' THEN
    RAISE EXCEPTION 'P4 FAIL: state 默认值非 proposed';
  END IF;
  RAISE NOTICE 'P4 PASS: 契约批次标识可落库，state 默认 proposed';
END $$;

-- P5 同租户同 batch_code 重发被拒（UNIQUE (tenant_id, batch_code)）
DO $$
DECLARE
  proj uuid; doe uuid; snap uuid;
BEGIN
  SELECT id INTO proj FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'P-VERIFY-A';
  SELECT id INTO doe FROM doe_design
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'DOE-VERIFY-P';
  SELECT id INTO snap FROM dataset_snapshot
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'SNP-VERIFY-P';
  BEGIN
    INSERT INTO recommendation (tenant_id, project_id, batch_id, batch_code,
                                candidates_json, scores_json, model_version,
                                constraint_set_version, input_snapshot_id)
    VALUES ('00000000-0000-4000-8000-00000000000a', proj, doe,
            'RB-VERIFY-P-0001', '[]'::jsonb, '{}'::jsonb, 'M-v1.0.0',
            'rules:default', snap);
    RAISE EXCEPTION 'P5 FAIL: 同租户同 batch_code 重发未被拒';
  EXCEPTION
    WHEN unique_violation THEN
      RAISE NOTICE 'P5 PASS: 同租户同 batch_code 重发被拒';
  END;
END $$;

-- P6 跨租户同 batch_code 合法（唯一约束是 per-tenant 语义）
DO $$
DECLARE
  proj uuid; snap uuid;
BEGIN
  SELECT id INTO proj FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b'
     AND code = 'P-VERIFY-B';
  IF proj IS NULL THEN
    -- 租户 B 无项目夹具时先建（普通表，可清理；沿用合成占位口径）
    INSERT INTO project (tenant_id, code, name, material_system)
    VALUES ('00000000-0000-4000-8000-00000000000b', 'P-VERIFY-B',
            '验证项目 B', 'epoxy')
    ON CONFLICT (tenant_id, code) DO UPDATE
      SET name = EXCLUDED.name
    RETURNING id INTO proj;
  END IF;
  INSERT INTO dataset_snapshot (tenant_id, code, scope_json, storage_ref,
                                row_count, content_hash, created_by)
  VALUES ('00000000-0000-4000-8000-00000000000b', 'SNP-VERIFY-P',
          '{"verify": true}'::jsonb, 'minio://verify/snp-p-b.json', 0,
          'sha256:0000000000000000000000000000000000000000000000000000000000000000',
          'verify')
  ON CONFLICT (tenant_id, code) DO NOTHING;
  SELECT id INTO snap FROM dataset_snapshot
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000b'
     AND code = 'SNP-VERIFY-P';

  INSERT INTO recommendation (tenant_id, project_id, batch_code,
                              candidates_json, scores_json, model_version,
                              constraint_set_version, input_snapshot_id)
  VALUES ('00000000-0000-4000-8000-00000000000b', proj,
          'RB-VERIFY-P-0001', '[]'::jsonb, '{}'::jsonb, 'M-v1.0.0',
          'rules:default', snap);
  RAISE NOTICE 'P6 PASS: 跨租户同 batch_code 合法（per-tenant 唯一）';
END $$;

-- P7 采纳回写：state → accepted + decided_by/decided_at（experiment-svc 语义）
DO $$
DECLARE
  n int;
BEGIN
  UPDATE recommendation
     SET state = 'accepted', decided_by = '工程师A', decided_at = now()
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND batch_code = 'RB-VERIFY-P-0001';
  SELECT count(*) INTO n FROM recommendation
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND batch_code = 'RB-VERIFY-P-0001'
     AND state = 'accepted' AND decided_by = '工程师A'
     AND decided_at IS NOT NULL;
  IF n IS DISTINCT FROM 1 THEN
    RAISE EXCEPTION 'P7 FAIL: 采纳回写后状态/决定人/决定时间不全';
  END IF;
  RAISE NOTICE 'P7 PASS: 采纳回写（accepted / decided_by / decided_at）在位';
END $$;

-- P8 ALTER 后 RLS 不弱化：recommendation 仍 FORCE RLS（补列不动表策略）
DO $$
DECLARE
  rls boolean; force_rls boolean;
BEGIN
  SELECT relrowsecurity, relforcerowsecurity INTO rls, force_rls
    FROM pg_class WHERE relname = 'recommendation';
  IF rls IS DISTINCT FROM TRUE OR force_rls IS DISTINCT FROM TRUE THEN
    RAISE EXCEPTION 'P8 FAIL: ALTER 后 RLS 被弱化（rowsecurity=%, force=%）',
                    rls, force_rls;
  END IF;
  RAISE NOTICE 'P8 PASS: 补列后 FORCE RLS 保持';
END $$;

-- 清理测试行（dataset_snapshot 为 append-only，保留至整轮 down 重建）
DELETE FROM recommendation WHERE batch_code LIKE 'RB-VERIFY-%';
DELETE FROM doe_design WHERE code LIKE 'DOE-VERIFY-P%';

\echo '== P 组 006 断言全部通过 =='
