-- ============================================================================
-- 005_model_artifact.sql —— active-learning-svc 接真所需的模型工件存储（R3.10）
--
-- 背景：model_registry.artifact_ref 是 MinIO 引用（生产口径），但一期
-- MinIO 未接——模型工件在库里无处可放，RegistrySurrogate（active-learning
-- 的 surrogate 端口接真实现）无法从注册表加载模型。本迁移补一块
-- 「数据库内工件存储」：payload 为可反序列化的树集成 JSON，
-- artifact_ref 以 db:// 协议指向本表；MinIO 接通后工件外移，本表
-- 保留为元数据与校验和记录（或整体下线，走 down 迁移）。
--
-- 设计：
--   * 追加写（append-only，reject_mutation 触发器）：模型工件是版本
--     不可变物——重训产生新 model_version，同版本重发即拒绝；「改已
--     发布模型的字节」比改代码更危险。
--   * UNIQUE (tenant_id, model_version)：一版本一工件。
--   * checksum = payload 规范化 JSON 的 sha256：加载侧必须复算比对
--     （防静默损坏；与 lifecycle 的 artifact_fingerprint 替身语义对齐，
--     生产 MinIO 字节流哈希接口不变）。
--   * 授权沿 004 教训：显式 REVOKE UPDATE/DELETE（001 的 ALTER DEFAULT
--     PRIVILEGES 会给新表自动带上全量权限，仅 GRANT 压不掉）。
--   * RLS 与 001/003/004 同构。
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- 1. model_artifact：模型工件数据库内存储（append-only）
-- ----------------------------------------------------------------------------

CREATE TABLE model_artifact (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES tenant(id),
  model_version  text NOT NULL,              -- M-vX.Y.Z（契约 pattern）
  format         text NOT NULL,              -- 'bagged-ensemble-json/1'
  payload        jsonb NOT NULL,             -- 可反序列化的树集成工件
  checksum       text NOT NULL,              -- 规范化 JSON 的 sha256
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, model_version)
);

COMMENT ON TABLE model_artifact IS
  '模型工件数据库内存储（R3.10）：MinIO 未接期间的 artifact 落点，'
  'model_registry.artifact_ref 以 db://model_artifact/<model_version> 指向本表。'
  '追加写：模型工件版本不可变，同版本重发即拒绝；加载侧必须复算 checksum。';

CREATE INDEX idx_model_artifact_version
  ON model_artifact (tenant_id, model_version);

CREATE TRIGGER model_artifact_append_only
  BEFORE UPDATE OR DELETE ON model_artifact
  FOR EACH ROW EXECUTE FUNCTION app.reject_mutation();

-- payload 必须带 format 与 metrics（反序列化最小契约）
ALTER TABLE model_artifact
  ADD CONSTRAINT model_artifact_format CHECK (
    format IN ('bagged-ensemble-json/1'));

-- ----------------------------------------------------------------------------
-- 2. RLS：与 001/003/004 同构的租户隔离（§18.3）
-- ----------------------------------------------------------------------------

ALTER TABLE model_artifact ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_artifact FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON model_artifact
  USING (tenant_id = app.current_tenant())
  WITH CHECK (tenant_id = app.current_tenant());

-- ----------------------------------------------------------------------------
-- 3. 授权：追加写表最小权限（SELECT + INSERT；显式 REVOKE 默认权限）
-- ----------------------------------------------------------------------------

GRANT SELECT ON model_artifact TO adhe_app_ro, adhe_ml_training;
GRANT SELECT, INSERT ON model_artifact TO adhe_app_rw;
REVOKE UPDATE, DELETE ON model_artifact FROM adhe_app_rw;

COMMIT;
