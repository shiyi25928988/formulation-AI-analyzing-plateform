-- ============================================================================
-- 001/002 迁移执行验证 —— A 结构口径 + B 状态机与追加写（保留项 2 / B01 DoD 补跑）
--
-- 用法（须在 001 + 002 均已 up 的库上、以 superuser 执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/001_002_assertions.sql
--
-- 约定：
--   * 纯 SQL，零外部依赖；任何断言不成立即 RAISE EXCEPTION，psql 以非零码退出；
--   * 夹具为合成占位（tenant code = T-VERIFY-*，UUID 全零前缀），不含真实配方或
--     实测值（数据红线，见 db/migrations/README.md §7）；
--   * UUID 一律写字面量：psql 变量不在 dollar-quoted 块内插值；
--   * RLS 相关断言在 001_002_rls_assertions.sql 中以非超管角色执行——superuser
--     绕过 RLS，在此文件中验证无意义。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== A. 结构口径 =='

-- A1 表数量：24 张（21 业务表 + 3 张 audit_event 分区）
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM information_schema.tables
   WHERE table_schema = 'public' AND table_type = 'BASE TABLE';
  IF n <> 24 THEN
    RAISE EXCEPTION 'A1 FAIL: 期望 24 张表，实际 %', n;
  END IF;
  RAISE NOTICE 'A1 PASS: 24 张表';
END $$;

-- A2 枚举数量与关键取值（口径与架构 §6.1 / §5.2 / §3.3 对齐）
DO $$
DECLARE
  n int;
  states text;
  stages text;
  levels text;
  intervals text;
BEGIN
  SELECT count(*) INTO n FROM pg_type t
    JOIN pg_namespace ns ON ns.oid = t.typnamespace
   WHERE t.typtype = 'e' AND ns.nspname = 'public';
  IF n <> 10 THEN
    RAISE EXCEPTION 'A2 FAIL: 期望 10 个枚举，实际 %', n;
  END IF;

  SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder) INTO states
    FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid
   WHERE t.typname = 'experiment_state';
  IF states <> 'RECOMMENDED,REVIEWED,SCHEDULED,IN_PROGRESS,COMPLETED,QC_PENDING,ACCEPTED,REJECTED,CANCELLED' THEN
    RAISE EXCEPTION 'A2 FAIL: experiment_state 九态口径不符：%', states;
  END IF;

  SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder) INTO stages
    FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid
   WHERE t.typname = 'model_stage';
  IF stages <> 'registered,shadow,canary,production,deprecated' THEN
    RAISE EXCEPTION 'A2 FAIL: model_stage 口径不符：%', stages;
  END IF;

  SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder) INTO levels
    FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid
   WHERE t.typname = 'quality_rule_level';
  IF levels <> 'blocking,warning,hint' THEN
    RAISE EXCEPTION 'A2 FAIL: quality_rule_level 三级口径不符：%', levels;
  END IF;

  -- interval_level 三档由 CHECK 约束承载（§5.2）
  SELECT min(pg_get_constraintdef(c.oid)) INTO intervals
    FROM pg_constraint c
    JOIN pg_class r ON r.oid = c.conrelid
   WHERE r.relname = 'prediction_log' AND c.conname LIKE '%interval_level%';
  IF intervals IS NULL
     OR intervals NOT LIKE '%0.50%'
     OR intervals NOT LIKE '%0.70%'
     OR intervals NOT LIKE '%0.90%' THEN
    RAISE EXCEPTION 'A2 FAIL: prediction_log.interval_level 三档约束缺失：%', intervals;
  END IF;

  RAISE NOTICE 'A2 PASS: 10 枚举 + 九态 / 五阶段 / 三级 / 三档口径一致';
END $$;

-- A3 RLS：19 张业务表 + audit_event 全部 ENABLE + FORCE
DO $$
DECLARE
  missing text;
  expected text[] := ARRAY[
    'project','material','material_batch','formula','formula_version','formula_component',
    'process_condition','metric_definition','doe_design','experiment','test_result',
    'quality_rule','prediction_log','feature_set','dataset_snapshot','model_registry',
    'recommendation','calib_stat','lineage_edge','audit_event'];
BEGIN
  IF array_length(expected, 1) <> 20 THEN
    RAISE EXCEPTION 'A3 FAIL: 期望清单长度应为 20';
  END IF;

  SELECT string_agg(name, ',') INTO missing
    FROM unnest(expected) AS t(name)
   WHERE NOT EXISTS (
     SELECT 1 FROM pg_class c
       JOIN pg_namespace ns ON ns.oid = c.relnamespace
      WHERE ns.nspname = 'public' AND c.relname = name
        AND c.relrowsecurity AND c.relforcerowsecurity);
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'A3 FAIL: 以下表未启用 FORCE RLS：%', missing;
  END IF;
  RAISE NOTICE 'A3 PASS: 20 张表全部 ENABLE + FORCE ROW LEVEL SECURITY';
END $$;

-- A4 触发器：4 个（B01 三个 + B09 一个）
-- 注意：分区父表上的行级触发器会自动克隆到每个分区（audit_event_append_only
-- 因此出现 4 次），统计须限定在非分区表上。
DO $$
DECLARE
  got text;
  want text := 'audit_event_append_only,experiment_state_guard,formula_version_append_only,model_stage_guard';
BEGIN
  SELECT string_agg(t.tgname, ',' ORDER BY t.tgname) INTO got
    FROM pg_trigger t
    JOIN pg_class c ON c.oid = t.tgrelid
   WHERE NOT t.tgisinternal AND NOT c.relispartition;
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION 'A4 FAIL: 触发器集合不符，期望 %，实际 %', want, got;
  END IF;
  RAISE NOTICE 'A4 PASS: 4 个触发器齐备（分区副本已排除）';
END $$;

-- A5 三个组角色存在且 NOLOGIN（§18.3 最小权限）
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(r, ',') INTO bad
    FROM unnest(ARRAY['adhe_app_rw','adhe_app_ro','adhe_ml_training']) AS r
   WHERE NOT EXISTS (
     SELECT 1 FROM pg_roles WHERE rolname = r AND rolcanlogin = false);
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'A5 FAIL: 角色缺失或可登录：%', bad;
  END IF;
  RAISE NOTICE 'A5 PASS: 三个组角色存在且 NOLOGIN';
END $$;

-- A6 audit_event 分区：2 个月度分区 + default 兜底
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM pg_inherits i
    JOIN pg_class p ON p.oid = i.inhparent
   WHERE p.relname = 'audit_event';
  IF n <> 3 THEN
    RAISE EXCEPTION 'A6 FAIL: audit_event 期望 3 个分区，实际 %', n;
  END IF;
  RAISE NOTICE 'A6 PASS: audit_event 3 个分区（2 月度 + default）';
END $$;

\echo '== B. 状态机与追加写 =='

-- B0 夹具：两个租户 + 各一个项目（合成占位）
INSERT INTO tenant (id, code, name) VALUES
  ('00000000-0000-4000-8000-00000000000a', 'T-VERIFY-A', '验证租户 A'),
  ('00000000-0000-4000-8000-00000000000b', 'T-VERIFY-B', '验证租户 B');

INSERT INTO project (tenant_id, code, name, material_system) VALUES
  ('00000000-0000-4000-8000-00000000000a', 'P-VERIFY-A', '验证项目 A', 'epoxy'),
  ('00000000-0000-4000-8000-00000000000b', 'P-VERIFY-B', '验证项目 B', 'silicone');

-- B1 formula_version 追加写：UPDATE / DELETE 均必须被拒
DO $$
DECLARE
  fid uuid;
  vid uuid;
  err text;
BEGIN
  INSERT INTO formula (tenant_id, project_id, code, created_by)
  SELECT '00000000-0000-4000-8000-00000000000a', id, 'F-VERIFY-1', 'verify'
    FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a'
     AND code = 'P-VERIFY-A'
  RETURNING id INTO fid;

  INSERT INTO formula_version (tenant_id, formula_id, version_no, snapshot_json, created_by)
  VALUES ('00000000-0000-4000-8000-00000000000a', fid, 1, '{"components":[]}'::jsonb, 'verify')
  RETURNING id INTO vid;

  BEGIN
    UPDATE formula_version SET change_reason = 'mutate' WHERE id = vid;
    RAISE EXCEPTION 'B1 FAIL: formula_version UPDATE 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%append-only%' THEN
      RAISE EXCEPTION 'B1 FAIL: UPDATE 拒绝原因不是 append-only：%', err;
    END IF;
  END;

  BEGIN
    DELETE FROM formula_version WHERE id = vid;
    RAISE EXCEPTION 'B1 FAIL: formula_version DELETE 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%append-only%' THEN
      RAISE EXCEPTION 'B1 FAIL: DELETE 拒绝原因不是 append-only：%', err;
    END IF;
  END;

  RAISE NOTICE 'B1 PASS: formula_version 追加写（UPDATE/DELETE 均被拒）';
END $$;

-- B2 audit_event 追加写 + 分区路由
DO $$
DECLARE
  err text;
  n int;
BEGIN
  INSERT INTO audit_event (tenant_id, actor, action, object_ref, ts)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'verify', 'verify.insert',
          'verify:obj', '2026-11-15 00:00:00+00');

  SELECT count(*) INTO n FROM audit_event_2026_11 WHERE object_ref = 'verify:obj';
  IF n <> 1 THEN
    RAISE EXCEPTION 'B2 FAIL: 2026-11 事件未路由到月度分区（n=%）', n;
  END IF;

  INSERT INTO audit_event (tenant_id, actor, action, object_ref, ts)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'verify', 'verify.insert',
          'verify:obj-far', '2030-01-01 00:00:00+00');

  SELECT count(*) INTO n FROM audit_event_default WHERE object_ref = 'verify:obj-far';
  IF n <> 1 THEN
    RAISE EXCEPTION 'B2 FAIL: 区间外事件未落到 default 兜底分区（n=%）', n;
  END IF;

  BEGIN
    UPDATE audit_event SET actor = 'tamper' WHERE object_ref = 'verify:obj';
    RAISE EXCEPTION 'B2 FAIL: audit_event UPDATE 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%append-only%' THEN
      RAISE EXCEPTION 'B2 FAIL: 拒绝原因不是 append-only：%', err;
    END IF;
  END;

  RAISE NOTICE 'B2 PASS: audit_event 追加写 + 分区路由（月度 + default 兜底）';
END $$;

-- B3 experiment 九态：INSERT 必须从 RECOMMENDED 起步
DO $$
DECLARE
  pid uuid;
  vid uuid;
  err text;
BEGIN
  SELECT id INTO pid FROM project
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a' AND code = 'P-VERIFY-A';
  SELECT id INTO vid FROM formula_version
   WHERE tenant_id = '00000000-0000-4000-8000-00000000000a' LIMIT 1;

  IF pid IS NULL OR vid IS NULL THEN
    RAISE EXCEPTION 'B3 FAIL: 前置夹具缺失（pid=% vid=%）', pid, vid;
  END IF;

  BEGIN
    INSERT INTO experiment (tenant_id, project_id, code, formula_version_id, state)
    VALUES ('00000000-0000-4000-8000-00000000000a', pid, 'E-VERIFY-BAD', vid, 'ACCEPTED');
    RAISE EXCEPTION 'B3 FAIL: 非 RECOMMENDED 起步的 INSERT 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%must start at RECOMMENDED%' THEN
      RAISE EXCEPTION 'B3 FAIL: 拒绝原因不符：%', err;
    END IF;
  END;

  INSERT INTO experiment (tenant_id, project_id, code, formula_version_id)
  VALUES ('00000000-0000-4000-8000-00000000000a', pid, 'E-VERIFY-1', vid);

  RAISE NOTICE 'B3 PASS: experiment INSERT 强制 RECOMMENDED 起步';
END $$;

-- B4 experiment 非法迁移被拒（跳态：RECOMMENDED -> ACCEPTED）
DO $$
DECLARE err text;
BEGIN
  BEGIN
    UPDATE experiment SET state = 'ACCEPTED' WHERE code = 'E-VERIFY-1';
    RAISE EXCEPTION 'B4 FAIL: 跳态迁移未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%illegal experiment transition%' THEN
      RAISE EXCEPTION 'B4 FAIL: 拒绝原因不符：%', err;
    END IF;
  END;
  RAISE NOTICE 'B4 PASS: experiment 跳态迁移被拒';
END $$;

-- B5 experiment 合法全链路 + QC 不过进 REJECTED（不回退）
DO $$
DECLARE
  steps text[] := ARRAY['REVIEWED','SCHEDULED','IN_PROGRESS','COMPLETED','QC_PENDING','ACCEPTED'];
  s text;
  eid uuid;
BEGIN
  SELECT id INTO eid FROM experiment WHERE code = 'E-VERIFY-1';
  FOREACH s IN ARRAY steps LOOP
    UPDATE experiment SET state = s::experiment_state WHERE id = eid;
  END LOOP;

  IF (SELECT state FROM experiment WHERE id = eid) <> 'ACCEPTED' THEN
    RAISE EXCEPTION 'B5 FAIL: 合法链路未走到 ACCEPTED';
  END IF;

  INSERT INTO experiment (tenant_id, project_id, code, formula_version_id)
  SELECT tenant_id, project_id, 'E-VERIFY-2', formula_version_id
    FROM experiment WHERE id = eid;

  UPDATE experiment SET state = 'REVIEWED'    WHERE code = 'E-VERIFY-2';
  UPDATE experiment SET state = 'SCHEDULED'   WHERE code = 'E-VERIFY-2';
  UPDATE experiment SET state = 'IN_PROGRESS' WHERE code = 'E-VERIFY-2';
  UPDATE experiment SET state = 'COMPLETED'   WHERE code = 'E-VERIFY-2';
  UPDATE experiment SET state = 'QC_PENDING'  WHERE code = 'E-VERIFY-2';
  UPDATE experiment
     SET state = 'REJECTED', state_reason = 'verify: blocking QC'
   WHERE code = 'E-VERIFY-2';

  IF (SELECT state FROM experiment WHERE code = 'E-VERIFY-2') <> 'REJECTED' THEN
    RAISE EXCEPTION 'B5 FAIL: QC 不过分支未走到 REJECTED';
  END IF;

  RAISE NOTICE 'B5 PASS: experiment 合法链路 + QC 不过进 REJECTED 均可走通';
END $$;

-- B6 experiment 终态不可再迁移（ACCEPTED -> REVIEWED）
DO $$
DECLARE err text;
BEGIN
  BEGIN
    UPDATE experiment SET state = 'REVIEWED' WHERE code = 'E-VERIFY-1';
    RAISE EXCEPTION 'B6 FAIL: 终态回退未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%illegal experiment transition%' THEN
      RAISE EXCEPTION 'B6 FAIL: 拒绝原因不符：%', err;
    END IF;
  END;
  RAISE NOTICE 'B6 PASS: experiment 终态不可回退';
END $$;

-- B7 model_registry（002）：INSERT 必须从 registered 起步（门禁失败 = 不入册）
DO $$
DECLARE
  fsid uuid;
  snid uuid;
  err text;
BEGIN
  INSERT INTO feature_set (tenant_id, version, definition_hash, generator_version)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'FS-VERIFY-1', 'sha256:verify', 'verify')
  RETURNING id INTO fsid;

  INSERT INTO dataset_snapshot (tenant_id, code, storage_ref, content_hash, created_by)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'SNAP-VERIFY-1',
          'minio://verify/snap', 'sha256:verify', 'verify')
  RETURNING id INTO snid;

  BEGIN
    INSERT INTO model_registry (tenant_id, model_type, version, feature_set_id,
                                dataset_snapshot_id, stage, artifact_ref)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'lgbm_multitask', 'MV-VERIFY-BAD',
            fsid, snid, 'production', 'minio://verify/bad');
    RAISE EXCEPTION 'B7 FAIL: 非 registered 起步的 INSERT 未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%must start at registered%' THEN
      RAISE EXCEPTION 'B7 FAIL: 拒绝原因不符：%', err;
    END IF;
  END;

  INSERT INTO model_registry (tenant_id, model_type, version, feature_set_id,
                              dataset_snapshot_id, artifact_ref)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'lgbm_multitask', 'MV-VERIFY-1',
          fsid, snid, 'minio://verify/m1');

  RAISE NOTICE 'B7 PASS: model_registry INSERT 强制 registered 起步';
END $$;

-- B8 model_registry 白名单：T1–T4 合法，跳级与回退非法
DO $$
DECLARE
  mid uuid;
  err text;
BEGIN
  SELECT id INTO mid FROM model_registry WHERE version = 'MV-VERIFY-1';

  BEGIN
    UPDATE model_registry SET stage = 'production' WHERE id = mid;
    RAISE EXCEPTION 'B8 FAIL: registered -> production 跳级未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%illegal model transition%' THEN
      RAISE EXCEPTION 'B8 FAIL: 跳级拒绝原因不符：%', err;
    END IF;
  END;

  UPDATE model_registry SET stage = 'shadow'     WHERE id = mid;  -- T1
  UPDATE model_registry SET stage = 'canary'     WHERE id = mid;  -- T2
  UPDATE model_registry SET stage = 'production' WHERE id = mid;  -- T3

  BEGIN
    UPDATE model_registry SET stage = 'canary' WHERE id = mid;
    RAISE EXCEPTION 'B8 FAIL: production -> canary 回退未被拒绝';
  EXCEPTION WHEN OTHERS THEN
    err := SQLERRM;
    IF err NOT LIKE '%illegal model transition%' THEN
      RAISE EXCEPTION 'B8 FAIL: 回退拒绝原因不符：%', err;
    END IF;
  END;

  UPDATE model_registry SET stage = 'deprecated' WHERE id = mid;  -- T4

  IF (SELECT stage FROM model_registry WHERE id = mid) <> 'deprecated' THEN
    RAISE EXCEPTION 'B8 FAIL: T4 未生效';
  END IF;

  RAISE NOTICE 'B8 PASS: model_registry T1–T4 合法，跳级与回退均被拒';
END $$;

-- B9 model_registry T5：canary -> deprecated（灰度不过直接下线）
DO $$
DECLARE mid uuid;
BEGIN
  INSERT INTO model_registry (tenant_id, model_type, version, feature_set_id,
                              dataset_snapshot_id, artifact_ref)
  SELECT '00000000-0000-4000-8000-00000000000a', 'lgbm_multitask', 'MV-VERIFY-2',
         feature_set_id, dataset_snapshot_id, 'minio://verify/m2'
    FROM model_registry WHERE version = 'MV-VERIFY-1'
  RETURNING id INTO mid;

  UPDATE model_registry SET stage = 'shadow'     WHERE id = mid;
  UPDATE model_registry SET stage = 'canary'     WHERE id = mid;
  UPDATE model_registry SET stage = 'deprecated' WHERE id = mid;  -- T5

  IF (SELECT stage FROM model_registry WHERE id = mid) <> 'deprecated' THEN
    RAISE EXCEPTION 'B9 FAIL: T5 未生效';
  END IF;
  RAISE NOTICE 'B9 PASS: model_registry T5（canary -> deprecated）可走通';
END $$;

-- B10 非 stage 列更新不触发守卫（幂等写不误报）
DO $$
BEGIN
  UPDATE model_registry SET metrics_json = '{"rmse":0.1}'::jsonb
   WHERE version = 'MV-VERIFY-1';
  RAISE NOTICE 'B10 PASS: 非 stage 列更新不触发守卫';
END $$;

\echo ''
\echo 'ASSERTIONS A+B PASSED'
