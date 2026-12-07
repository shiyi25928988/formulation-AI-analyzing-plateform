-- ============================================================================
-- 003_datahub_event_store.down.sql —— 003 的逆操作
--
-- 依赖顺序：先撤触发器与授权，再按依赖逆序 DROP 表，最后还原 quality_rule 列名。
-- quality_rule 的 expression / scope_json 为 003 新增，删除即回到 001 口径；
-- rule_id / message 更名还原为 code / description。
-- ============================================================================

BEGIN;

-- 1. 授权撤销（须在 DROP TABLE 之前）
REVOKE ALL ON domain_event, domain_event_chain_head, qc_reject, qc_review_queue
  FROM adhe_app_rw, adhe_app_ro, adhe_ml_training;

-- 2. 触发器与策略随表删除；显式 DROP TRIGGER 保持与 001.down 同构
DROP TRIGGER IF EXISTS domain_event_append_only ON domain_event;
DROP TRIGGER IF EXISTS qc_reject_append_only ON qc_reject;

-- 3. 按依赖逆序删表（chain_head 被 domain_event 逻辑引用，先删子表再删头表）
DROP TABLE IF EXISTS qc_review_queue CASCADE;
DROP TABLE IF EXISTS qc_reject CASCADE;
DROP TABLE IF EXISTS domain_event CASCADE;
DROP TABLE IF EXISTS domain_event_chain_head CASCADE;

-- 4. 还原 quality_rule 到 001 口径
ALTER TABLE quality_rule DROP CONSTRAINT IF EXISTS chk_quality_rule_expression;
ALTER TABLE quality_rule DROP CONSTRAINT IF EXISTS chk_quality_rule_scope;
ALTER TABLE quality_rule DROP COLUMN IF EXISTS expression;
ALTER TABLE quality_rule DROP COLUMN IF EXISTS scope_json;
ALTER TABLE quality_rule RENAME COLUMN rule_id TO code;
ALTER TABLE quality_rule RENAME COLUMN message TO description;

COMMIT;
