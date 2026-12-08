-- 006 回滚：删除 batch_code 列与唯一索引（R3.13）
BEGIN;

DROP INDEX IF EXISTS uq_recommendation_batch_code;

ALTER TABLE recommendation
  DROP COLUMN IF EXISTS batch_code;

COMMIT;
