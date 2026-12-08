-- ============================================================================
-- 006_recommendation_batch_code.sql —— recommendation 批次落表所需的标识补齐
-- （R3.13：真库写侧接线 · recommendation 批次语义对齐）
--
-- 背景：active-learning-svc 的推荐批次以 ``recommendation_batch_id``
-- （RB-YYYYMMDD-xxxxxxxx，服务侧 _batch_id 生成）为契约标识，但 001 的
-- recommendation 表只有 uuid 主键 id 与 batch_id（FK → doe_design），契约
-- 批次标识无处可放。这是契约字段在库里无处可放的**第四次**出现
-- （事件信封 003 / quality_rule.expression 003 / experiment.priority 004 /
-- 本列 006）——只有接真库才看得见，内存替身与静态校验均无感。
--
-- 设计：
--   * batch_code 落契约批次标识，UNIQUE (tenant_id, batch_code)——批次可
--     反查，experiment-svc 采纳时按 code 解析 recommendation uuid 再落
--     experiment.recommendation_id（uuid FK 口径），批次语义就此对齐；
--   * 采纳回写（state → accepted / decided_by / decided_at）由
--     experiment-svc 在消费推荐时执行——recommendation 非 append-only，
--     state 枚举 'proposed'/'accepted'/'rejected'/'cancelled' 沿 001；
--   * 无默认值：历史数据为空（001 刚落地的表），NOT NULL 直接补；
--   * 权限：列继承表既有授权（005 教训：ALTER DEFAULT PRIVILEGES 只影响
--     新表，补列无需额外 REVOKE/GRANT）。
-- ============================================================================

BEGIN;

ALTER TABLE recommendation
  ADD COLUMN batch_code text NOT NULL;

CREATE UNIQUE INDEX uq_recommendation_batch_code
  ON recommendation (tenant_id, batch_code);

COMMENT ON COLUMN recommendation.batch_code IS
  '契约推荐批次标识（RB-YYYYMMDD-xxxxxxxx）；001 漏列，006 补齐（R3.13）。'
  'experiment-svc 按 code 解析 uuid 后落 experiment.recommendation_id。';

COMMIT;
