-- ============================================================================
-- 003 迁移执行验证 —— E 结构口径 + F 追加写 / 幂等 / 约束（R3.3）
--
-- 用法（须在 001 + 002 + 003 均已 up、且 001_002_assertions.sql 已跑过夹具的库上，
-- 以 superuser 执行）：
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/migrations/verify/003_assertions.sql
--
-- 约定与 001_002_assertions.sql 一致：纯 SQL、零外部依赖、断言不成立即
-- RAISE EXCEPTION、UUID 写字面量（psql 变量不在 dollar-quoted 块内插值）。
-- 夹具复用 001_002 的 T-VERIFY-A / T-VERIFY-B，不新建租户。
-- RLS 相关断言在 003_rls_assertions.sql 中以非超管角色执行。
-- ============================================================================

\set ON_ERROR_STOP on
SET client_min_messages TO notice;

\echo '== E. 003 结构口径 =='

-- E1 四张新表齐备
DO $$
DECLARE
  got  text;
  want text := 'domain_event,domain_event_chain_head,qc_reject,qc_review_queue';
BEGIN
  SELECT string_agg(table_name, ',' ORDER BY table_name) INTO got
    FROM information_schema.tables
   WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
     AND table_name IN ('domain_event','domain_event_chain_head',
                        'qc_reject','qc_review_queue');
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION 'E1 FAIL: 期望 %，实际 %', want, got;
  END IF;
  RAISE NOTICE 'E1 PASS: 4 张新表齐备';
END $$;

-- E2 quality_rule 补列与更名（对齐 §7.1 的 rule_id/level/expression/scope/message）
DO $$
DECLARE
  got  text;
  want text := 'enabled,expression,id,level,message,params_json,rule_id,scope_json,tenant_id';
BEGIN
  SELECT string_agg(column_name, ',' ORDER BY column_name) INTO got
    FROM information_schema.columns
   WHERE table_schema = 'public' AND table_name = 'quality_rule';
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION 'E2 FAIL: quality_rule 列集合不符，期望 %，实际 %', want, got;
  END IF;
  RAISE NOTICE 'E2 PASS: quality_rule 含 expression/scope_json，code/description 已更名为 rule_id/message';
END $$;

-- E3 触发器：003 新增两个追加写守卫（分区副本已排除）
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n
    FROM pg_trigger t
    JOIN pg_class c ON c.oid = t.tgrelid
    JOIN pg_namespace ns ON ns.oid = c.relnamespace
   WHERE NOT t.tgisinternal AND ns.nspname = 'public'
     AND t.tgname IN ('domain_event_append_only','qc_reject_append_only');
  IF n <> 2 THEN
    RAISE EXCEPTION 'E3 FAIL: 期望 2 个 003 触发器，实际 %', n;
  END IF;
  RAISE NOTICE 'E3 PASS: domain_event / qc_reject 追加写守卫齐备';
END $$;

-- E4 domain_event 幂等三唯一约束齐备
DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n
    FROM pg_constraint con
    JOIN pg_class c ON c.oid = con.conrelid
   WHERE c.relname = 'domain_event' AND con.contype = 'u';
  IF n <> 3 THEN
    RAISE EXCEPTION 'E4 FAIL: domain_event 期望 3 个唯一约束，实际 %', n;
  END IF;
  RAISE NOTICE 'E4 PASS: domain_event 三唯一约束（event_id / idempotency_key / seq）';
END $$;

-- E5 quality_rule 可写入完整规则（expression + scope_json 生效）
DO $$
DECLARE rid uuid;
BEGIN
  INSERT INTO quality_rule (tenant_id, rule_id, level, expression, scope_json,
                            message, params_json)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'R-VERIFY-01', 'blocking',
          'min_field', '["*","*"]'::jsonb,
          'process: cure_temp below activation window',
          '{"index":4,"min":120.0}'::jsonb)
  RETURNING id INTO rid;

  IF rid IS NULL THEN
    RAISE EXCEPTION 'E5 FAIL: quality_rule 插入未返回 id';
  END IF;
  RAISE NOTICE 'E5 PASS: quality_rule 可存 expression + scope_json + params_json';
END $$;

\echo '== F. 追加写 / 幂等 / 约束 =='

-- F1 domain_event 追加写：UPDATE / DELETE 均必须被拒
DO $$
DECLARE
  eid uuid;
  err text;
BEGIN
  INSERT INTO domain_event (tenant_id, seq, event_id, source, type,
                            idempotency_key, data, prev_hash, hash)
  VALUES ('00000000-0000-4000-8000-00000000000a', 1, 'EVT-VERIFY-1',
          'data-hub-svc', 'FormulaImported', 'T-VERIFY-A:FormulaImported:IMP-1:1',
          '{"import_batch_id":"IMP-1","row_count":3,"blocked_count":1}'::jsonb,
          'GENESIS', 'hash-1')
  RETURNING id INTO eid;

  BEGIN
    UPDATE domain_event SET source = 'tampered' WHERE id = eid;
    RAISE EXCEPTION 'F1 FAIL: domain_event UPDATE 未被拒';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'F1 FAIL%' THEN RAISE; END IF;
  END;

  BEGIN
    DELETE FROM domain_event WHERE id = eid;
    RAISE EXCEPTION 'F1 FAIL: domain_event DELETE 未被拒';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'F1 FAIL%' THEN RAISE; END IF;
  END;

  RAISE NOTICE 'F1 PASS: domain_event 追加写（UPDATE/DELETE 均被拒）';
END $$;

-- F2 幂等：同租户重复 event_id 被拒；不同租户同 event_id 允许
DO $$
DECLARE err text;
BEGIN
  BEGIN
    INSERT INTO domain_event (tenant_id, seq, event_id, source, type,
                              idempotency_key, data, prev_hash, hash)
    VALUES ('00000000-0000-4000-8000-00000000000a', 2, 'EVT-VERIFY-1',
            'data-hub-svc', 'FormulaImported', 'T-VERIFY-A:FormulaImported:IMP-2:1',
            '{}'::jsonb, 'hash-1', 'hash-2');
    RAISE EXCEPTION 'F2 FAIL: 重复 event_id 未被拒';
  EXCEPTION WHEN unique_violation THEN
    NULL;
  END;

  -- 另一租户同 event_id：允许（幂等作用域是租户内）
  INSERT INTO domain_event (tenant_id, seq, event_id, source, type,
                            idempotency_key, data, prev_hash, hash)
  VALUES ('00000000-0000-4000-8000-00000000000b', 1, 'EVT-VERIFY-1',
          'data-hub-svc', 'FormulaImported', 'T-VERIFY-B:FormulaImported:IMP-1:1',
          '{}'::jsonb, 'GENESIS', 'hash-b1');

  RAISE NOTICE 'F2 PASS: event_id 租户内唯一，跨租户不冲突';
END $$;

-- F3 幂等键与序号唯一：重复 idempotency_key / 重复 (tenant, seq) 均被拒
DO $$
BEGIN
  BEGIN
    INSERT INTO domain_event (tenant_id, seq, event_id, source, type,
                              idempotency_key, data, prev_hash, hash)
    VALUES ('00000000-0000-4000-8000-00000000000a', 3, 'EVT-VERIFY-3',
            'data-hub-svc', 'FormulaImported', 'T-VERIFY-A:FormulaImported:IMP-1:1',
            '{}'::jsonb, 'hash-1', 'hash-3');
    RAISE EXCEPTION 'F3 FAIL: 重复 idempotency_key 未被拒';
  EXCEPTION WHEN unique_violation THEN
    NULL;
  END;

  BEGIN
    INSERT INTO domain_event (tenant_id, seq, event_id, source, type,
                              idempotency_key, data, prev_hash, hash)
    VALUES ('00000000-0000-4000-8000-00000000000a', 1, 'EVT-VERIFY-4',
            'data-hub-svc', 'FormulaImported', 'T-VERIFY-A:FormulaImported:IMP-9:1',
            '{}'::jsonb, 'GENESIS', 'hash-4');
    RAISE EXCEPTION 'F3 FAIL: 重复 (tenant_id, seq) 未被拒';
  EXCEPTION WHEN unique_violation THEN
    NULL;
  END;

  RAISE NOTICE 'F3 PASS: idempotency_key 与 (tenant_id, seq) 唯一约束生效';
END $$;

-- F4 哈希链头：可 upsert，且 seq/hash 单调推进
DO $$
DECLARE
  h1 text;
  h2 text;
  s1 bigint;
  s2 bigint;
BEGIN
  INSERT INTO domain_event_chain_head (tenant_id, last_seq, last_hash)
  VALUES ('00000000-0000-4000-8000-00000000000a', 3, 'hash-3')
  ON CONFLICT (tenant_id) DO UPDATE
    SET last_seq = EXCLUDED.last_seq, last_hash = EXCLUDED.last_hash,
        updated_at = now()
  RETURNING last_seq, last_hash INTO s1, h1;

  INSERT INTO domain_event_chain_head (tenant_id, last_seq, last_hash)
  VALUES ('00000000-0000-4000-8000-00000000000a', 4, 'hash-4')
  ON CONFLICT (tenant_id) DO UPDATE
    SET last_seq = EXCLUDED.last_seq, last_hash = EXCLUDED.last_hash,
        updated_at = now()
  RETURNING last_seq, last_hash INTO s2, h2;

  IF s1 <> 3 OR h1 <> 'hash-3' OR s2 <> 4 OR h2 <> 'hash-4' THEN
    RAISE EXCEPTION 'F4 FAIL: 链头推进异常 (%/% -> %/%)', s1, h1, s2, h2;
  END IF;
  RAISE NOTICE 'F4 PASS: 链头 upsert 单调推进（seq 3 -> 4）';
END $$;

-- F5 qc_reject 追加写 + reason_codes 非空约束
DO $$
DECLARE
  rid uuid;
  err text;
BEGIN
  INSERT INTO qc_reject (tenant_id, import_batch_id, line_no, candidate_id,
                         raw_row, reason_codes, problems, qc_report_ref,
                         rule_set_version)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'IMP-VERIFY', 7, 'C-VERIFY-1',
          '{"id":"C-VERIFY-1","x":[1,2,3]}'::jsonb, ARRAY['R-03','R-05'],
          '["domain: negative component / process value"]'::jsonb,
          'IMP-VERIFY', 'QC-abc123def456')
  RETURNING id INTO rid;

  BEGIN
    UPDATE qc_reject SET line_no = 8 WHERE id = rid;
    RAISE EXCEPTION 'F5 FAIL: qc_reject UPDATE 未被拒';
  EXCEPTION WHEN raise_exception THEN
    GET STACKED DIAGNOSTICS err = MESSAGE_TEXT;
    IF err LIKE 'F5 FAIL%' THEN RAISE; END IF;
  END;

  BEGIN
    INSERT INTO qc_reject (tenant_id, import_batch_id, line_no, raw_row,
                           reason_codes, qc_report_ref, rule_set_version)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'IMP-VERIFY', 9,
            '{}'::jsonb, ARRAY[]::text[], 'IMP-VERIFY', 'QC-abc123def456');
    RAISE EXCEPTION 'F5 FAIL: 空 reason_codes 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  RAISE NOTICE 'F5 PASS: qc_reject 追加写 + reason_codes 非空约束';
END $$;

-- F6 qc_reject 同批次同行号唯一（重导入须换新批次，不覆盖原始阻断行）
DO $$
BEGIN
  BEGIN
    INSERT INTO qc_reject (tenant_id, import_batch_id, line_no, raw_row,
                           reason_codes, qc_report_ref, rule_set_version)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'IMP-VERIFY', 7,
            '{}'::jsonb, ARRAY['R-03'], 'IMP-VERIFY', 'QC-abc123def456');
    RAISE EXCEPTION 'F6 FAIL: 同批次同行号重复插入未被拒';
  EXCEPTION WHEN unique_violation THEN
    NULL;
  END;
  RAISE NOTICE 'F6 PASS: (tenant, batch, line_no) 唯一——修正后重导入以新批次追加';
END $$;

-- F7 qc_review_queue：status 受控且可变更（复核结论），非法 status 被拒
DO $$
DECLARE qid uuid;
BEGIN
  INSERT INTO qc_review_queue (tenant_id, import_batch_id, line_no, candidate_id,
                               reasons)
  VALUES ('00000000-0000-4000-8000-00000000000a', 'IMP-VERIFY', 7, 'C-VERIFY-1',
          '["hint: naming convention violated"]'::jsonb)
  RETURNING id INTO qid;

  UPDATE qc_review_queue
     SET status = 'resolved', resolved_by = 'verifier', resolved_at = now()
   WHERE id = qid;

  BEGIN
    UPDATE qc_review_queue SET status = 'unknown' WHERE id = qid;
    RAISE EXCEPTION 'F7 FAIL: 非法 status 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  RAISE NOTICE 'F7 PASS: qc_review_queue status 受控且可变更';
END $$;

-- F8 quality_rule 约束：空 expression、非 2 元组 scope、非数组 scope 均被拒
DO $$
BEGIN
  BEGIN
    INSERT INTO quality_rule (tenant_id, rule_id, level, expression, scope_json, message)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'R-VERIFY-BAD-1', 'blocking',
            '', '["*","*"]'::jsonb, 'bad');
    RAISE EXCEPTION 'F8 FAIL: 空 expression 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  BEGIN
    INSERT INTO quality_rule (tenant_id, rule_id, level, expression, scope_json, message)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'R-VERIFY-BAD-2', 'blocking',
            'min_field', '["project"]'::jsonb, 'bad');
    RAISE EXCEPTION 'F8 FAIL: 非 2 元组 scope 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  -- 非数组 scope：必须落为 check_violation，而非 jsonb_array_length 的运行期错误。
  -- 约束用 CASE 求值，避免 AND 短路顺序不保证导致的错误类型漂移。
  BEGIN
    INSERT INTO quality_rule (tenant_id, rule_id, level, expression, scope_json, message)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'R-VERIFY-BAD-4', 'blocking',
            'min_field', '{"kind":"project"}'::jsonb, 'bad');
    RAISE EXCEPTION 'F8 FAIL: 非数组 scope 未被拒';
  EXCEPTION WHEN check_violation THEN
    NULL;
  END;

  RAISE NOTICE 'F8 PASS: quality_rule expression 非空 + scope 必为 2 元组数组';
END $$;

-- F9 quality_rule level 枚举三级（001 枚举，003 未改）
DO $$
DECLARE err text;
BEGIN
  BEGIN
    INSERT INTO quality_rule (tenant_id, rule_id, level, expression, scope_json, message)
    VALUES ('00000000-0000-4000-8000-00000000000a', 'R-VERIFY-BAD-3', 'fatal',
            'min_field', '["*","*"]'::jsonb, 'bad');
    RAISE EXCEPTION 'F9 FAIL: 非法 level 未被拒';
  EXCEPTION WHEN invalid_text_representation THEN
    NULL;
  END;
  RAISE NOTICE 'F9 PASS: quality_rule_level 三级枚举仍生效';
END $$;
