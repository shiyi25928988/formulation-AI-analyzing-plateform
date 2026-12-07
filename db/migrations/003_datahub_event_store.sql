-- ============================================================================
-- 003_datahub_event_store.sql —— data-hub 可运行化所需的存储补齐（R3.3）
--
-- 背景：001/002 落地后，「把 ingest 的内存 store 换成真 PostgreSQL」暴露三处
-- 存储缺口，均为静态校验与内存替身无法发现的真实缺陷：
--
--   1. §16.4 事件信封（10 字段）+ 审计哈希链在库里无处可放。
--      001 的 audit_event 是 §8.3 的 actor/action/object_ref 审计，与事件信封
--      零字段交集；骨架把两者混成一张表，正是口径错位的根因。本迁移新增
--      domain_event 承载信封与哈希链，audit_event 语义保持不变。
--
--   2. quality_rule 缺 expression 与 scope 两列（§7.1 明确规则按
--      rule_id, level, expression, scope, message 存储）。没有 expression
--      规则无法执行（谓词名存不下），没有 scope 项目/材料体系过滤失效。
--      同时把 code/description 更名为 rule_id/message，与 §7.1 及
--      ingest/rules.py 的 Rule 字段逐字对齐（001 从未被真实代码使用，无兼容负担）。
--
--   3. qc_reject（失败样本库）与 qc_review_queue（人工复核队列）在 001 中
--      不存在——B05 的两处内存替身表。失败样本库按「负结果一等数据」立场
--      追加写：修正后重导入以新批次追加，原始阻断行不删改。
--
-- 幂等键：domain_event 同时保留调用方幂等令牌 event_id（骨架 emit 语义）
-- 与 §16.4 规范幂等键 idempotency_key，两者均按租户唯一。
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- 1. domain_event：§16.4 事件信封 + 审计哈希链（append-only）
-- ----------------------------------------------------------------------------

CREATE TABLE domain_event (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- 信封 id（契约要求 uuid）
  tenant_id         uuid NOT NULL REFERENCES tenant(id),
  seq               bigint NOT NULL,                 -- 租户内单调序号，哈希链位置
  event_id          text NOT NULL,                   -- 调用方幂等令牌（骨架 emit(event_id=...)）
  source            text NOT NULL,                   -- §4.1 九服务之一
  type              text NOT NULL,                   -- events/catalog.json 注册类型
  spec_version      text NOT NULL DEFAULT '1.0',
  occurred_at       timestamptz NOT NULL DEFAULT now(),
  correlation_id    uuid,                            -- 跨服务链路追踪（§8.3）
  idempotency_key   text NOT NULL,                   -- (tenant_id, type, aggregate_id, aggregate_version)
  schema_version    text NOT NULL DEFAULT '1.0',
  aggregate_id      text,
  aggregate_version text,
  data              jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 信封 data（契约字段名）
  prev_hash         text NOT NULL,
  hash              text NOT NULL,
  UNIQUE (tenant_id, event_id),
  UNIQUE (tenant_id, idempotency_key),
  UNIQUE (tenant_id, seq)
);

COMMENT ON TABLE domain_event IS
  '§16.4 事件信封 + 审计哈希链。append-only；与 audit_event（§8.3 actor/action 审计）职责分离。';

CREATE INDEX idx_domain_event_type_time ON domain_event (tenant_id, type, occurred_at);
CREATE INDEX idx_domain_event_aggregate ON domain_event (tenant_id, aggregate_id);
CREATE INDEX idx_domain_event_correlation ON domain_event (tenant_id, correlation_id)
  WHERE correlation_id IS NOT NULL;

-- 哈希链头：每租户一行，写入时用 pg_advisory_xact_lock 串行化，
-- 保证 seq 与 prev_hash 在并发下仍然连续（§16.4 至少一次 + 消费端幂等）。
CREATE TABLE domain_event_chain_head (
  tenant_id   uuid PRIMARY KEY REFERENCES tenant(id),
  last_seq    bigint NOT NULL,
  last_hash   text NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER domain_event_append_only
  BEFORE UPDATE OR DELETE ON domain_event
  FOR EACH ROW EXECUTE FUNCTION app.reject_mutation();

-- ----------------------------------------------------------------------------
-- 2. quality_rule 补列 + 更名（对齐 §7.1 与 ingest/rules.py）
-- ----------------------------------------------------------------------------

ALTER TABLE quality_rule RENAME COLUMN code TO rule_id;
ALTER TABLE quality_rule RENAME COLUMN description TO message;

-- expression：内置谓词名（vector_shape / min_field / range_field / …）。
-- 白名单由 ingest/rules.py 的 PREDICATES 强制，禁 eval/exec（气隙与审计口径）。
ALTER TABLE quality_rule
  ADD COLUMN expression text NOT NULL DEFAULT '';

-- scope：2 元组 [scope_kind, scope_value]，如 ["*","*"] / ["project","P-0001"]
--        / ["material_system","epoxy"]。全局规则始终启用，其余按精确 scope 叠加。
ALTER TABLE quality_rule
  ADD COLUMN scope_json jsonb NOT NULL DEFAULT '["*","*"]'::jsonb;

ALTER TABLE quality_rule
  ADD CONSTRAINT chk_quality_rule_scope
  CHECK (CASE
           WHEN jsonb_typeof(scope_json) = 'array' THEN jsonb_array_length(scope_json) = 2
           ELSE false
         END);

ALTER TABLE quality_rule
  ADD CONSTRAINT chk_quality_rule_expression
  CHECK (expression <> '');

COMMENT ON COLUMN quality_rule.expression IS
  '内置谓词名，白名单见 ingest/rules.py PREDICATES；禁 eval/exec。';
COMMENT ON COLUMN quality_rule.scope_json IS
  '2 元组 [scope_kind, scope_value]；["*","*"] 为全局规则。';

-- ----------------------------------------------------------------------------
-- 3. qc_reject：失败样本库（append-only，负结果一等数据）
-- ----------------------------------------------------------------------------

CREATE TABLE qc_reject (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL REFERENCES tenant(id),
  import_batch_id   text NOT NULL,
  line_no           integer NOT NULL CHECK (line_no >= 1),
  candidate_id      text,
  raw_row           jsonb NOT NULL,                  -- 原始行原样留存，不脱敏不裁剪
  reason_codes      text[] NOT NULL CHECK (cardinality(reason_codes) >= 1),
  problems          jsonb NOT NULL DEFAULT '[]'::jsonb,
  qc_report_ref     text NOT NULL,
  rule_set_version  text NOT NULL,                   -- 内容寻址指纹，随快照冻结
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, import_batch_id, line_no)
);

COMMENT ON TABLE qc_reject IS
  '§3.3 阻断级失败样本库。追加写：修正后重导入以新批次追加，原始阻断行不删改。';

CREATE INDEX idx_qc_reject_batch ON qc_reject (tenant_id, import_batch_id, line_no);
CREATE INDEX idx_qc_reject_candidate ON qc_reject (tenant_id, candidate_id);

CREATE TRIGGER qc_reject_append_only
  BEFORE UPDATE OR DELETE ON qc_reject
  FOR EACH ROW EXECUTE FUNCTION app.reject_mutation();

-- ----------------------------------------------------------------------------
-- 4. qc_review_queue：hint 级人工复核队列（可变更）
-- ----------------------------------------------------------------------------

CREATE TABLE qc_review_queue (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id         uuid NOT NULL REFERENCES tenant(id),
  import_batch_id   text NOT NULL,
  line_no           integer NOT NULL CHECK (line_no >= 1),
  candidate_id      text,
  reasons           jsonb NOT NULL DEFAULT '[]'::jsonb,
  status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'resolved', 'dismissed')),
  resolved_by       text,
  resolved_at       timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, import_batch_id, line_no)
);

COMMENT ON TABLE qc_review_queue IS
  '§3.3 提示级人工复核队列。status 可变更（复核结论），原始 reasons 不改。';

CREATE INDEX idx_qc_review_pending ON qc_review_queue (tenant_id, status, created_at)
  WHERE status = 'pending';

-- ----------------------------------------------------------------------------
-- 5. RLS：新增表纳入与 001 同构的租户隔离（§18.3）
-- ----------------------------------------------------------------------------

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'domain_event','domain_event_chain_head','qc_reject','qc_review_queue'
  ] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format($f$
      CREATE POLICY tenant_isolation ON %I
        USING (tenant_id = app.current_tenant())
        WITH CHECK (tenant_id = app.current_tenant())
    $f$, t);
  END LOOP;
END
$$;

-- ----------------------------------------------------------------------------
-- 6. 授权：沿用 001 的最小权限三角色（§18.3）
-- ----------------------------------------------------------------------------

GRANT SELECT ON domain_event, domain_event_chain_head, qc_reject, qc_review_queue
  TO adhe_app_ro, adhe_ml_training;
GRANT SELECT, INSERT, UPDATE, DELETE
  ON domain_event, domain_event_chain_head, qc_reject, qc_review_queue
  TO adhe_app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO adhe_app_rw;

COMMIT;
