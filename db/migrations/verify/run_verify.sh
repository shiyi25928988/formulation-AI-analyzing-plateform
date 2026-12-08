#!/usr/bin/env bash
# ============================================================================
# 001/002 迁移执行验证驱动（保留项 2 / B01 DoD 补跑）
#
# 覆盖：up -> 断言 -> down -> up -> 再断言（验证 down 干净、可重复 up）
# 用法：
#   bash db/migrations/verify/run_verify.sh            # Docker 一次性验证（推荐）
#   DATABASE_URL=postgres://... bash db/migrations/verify/run_verify.sh   # 已有 PG 实例
#
# 退出码：0 = 全通过；非 0 = 失败（psql 原样透出错误）
# ============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIG="$(cd "$HERE/.." && pwd)"
IMAGE="${PG_IMAGE:-postgres:16-alpine}"
CONTAINER="adheform-migverify-$$"

cleanup() {
  if [ -n "${STARTED_CONTAINER:-}" ]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
fail() { printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; exit 1; }

if [ -n "${DATABASE_URL:-}" ]; then
  step "使用外部 PG 实例（DATABASE_URL 已设置）"
  psql_run() { psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -X -q "$@"; }
else
  step "启动一次性 PostgreSQL 容器（$IMAGE）"
  docker run -d --name "$CONTAINER" \
    -e POSTGRES_PASSWORD=verify \
    -e POSTGRES_DB=adheform \
    "$IMAGE" >/dev/null
  STARTED_CONTAINER=1

  step "等待数据库就绪"
  # 注意：官方入口脚本会先起一个仅监听 socket 的临时 init server，
  # pg_isready 可能在其上假阳性；必须以真实查询成功为准。
  ready=0
  for _ in $(seq 1 90); do
    if docker exec "$CONTAINER" \
         psql -U postgres -d adheform -X -q -tAc 'SELECT 1' >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  [ "$ready" = "1" ] || fail "数据库 90 秒内未就绪"

  psql_run() {
    docker exec -i "$CONTAINER" \
      psql -U postgres -d adheform -v ON_ERROR_STOP=1 -X -q "$@"
  }
fi

run_file() {
  local f="$1"
  if [ -n "${DATABASE_URL:-}" ]; then
    psql_run -f "$f"
  else
    psql_run -f - < "$f"
  fi
}

step "up 001_init_schema"
run_file "$MIG/001_init_schema.sql"

step "up 002_model_stage_guard"
run_file "$MIG/002_model_stage_guard.sql"

step "断言 A+B（结构口径 / 状态机 / 追加写）"
run_file "$HERE/001_002_assertions.sql"

step "断言 C+D（RLS 隔离 / 角色权限）"
run_file "$HERE/001_002_rls_assertions.sql"

step "up 003_datahub_event_store"
run_file "$MIG/003_datahub_event_store.sql"

step "断言 E+F（003 结构口径 / 追加写 / 幂等 / 约束）"
run_file "$HERE/003_assertions.sql"

step "断言 G+H（003 RLS 隔离 / 角色权限）"
run_file "$HERE/003_rls_assertions.sql"

step "up 004_experiment_state_log"
run_file "$MIG/004_experiment_state_log.sql"

step "断言 I+J（004 结构口径 / 状态日志 / 追加写 / 约束）"
run_file "$HERE/004_assertions.sql"

step "断言 K+L（004 RLS 隔离 / 角色权限）"
run_file "$HERE/004_rls_assertions.sql"

step "up 005_model_artifact"
run_file "$MIG/005_model_artifact.sql"

step "断言 M（005 结构口径 / 追加写 / 唯一性 / checksum）"
run_file "$HERE/005_assertions.sql"

step "断言 N+O（005 RLS 隔离 / 角色权限）"
run_file "$HERE/005_rls_assertions.sql"

step "up 006_recommendation_batch_code"
run_file "$MIG/006_recommendation_batch_code.sql"

step "断言 P（006 batch_code 结构口径 / 唯一性 / 采纳回写 / RLS 保持）"
run_file "$HERE/006_assertions.sql"

step "down 006_recommendation_batch_code"
run_file "$MIG/006_recommendation_batch_code.down.sql"

step "down 005_model_artifact"
run_file "$MIG/005_model_artifact.down.sql"

step "down 004_experiment_state_log"
run_file "$MIG/004_experiment_state_log.down.sql"

step "down 003_datahub_event_store"
run_file "$MIG/003_datahub_event_store.down.sql"

step "down 002_model_stage_guard"
run_file "$MIG/002_model_stage_guard.down.sql"

step "down 001_init_schema"
run_file "$MIG/001_init_schema.down.sql"

step "验证 down 干净（无残留表 / 枚举 / app schema）"
psql_run -c "
DO \$\$
DECLARE
  n_tables int;
  n_types  int;
  n_schema int;
BEGIN
  SELECT count(*) INTO n_tables FROM information_schema.tables
   WHERE table_schema = 'public' AND table_type = 'BASE TABLE';
  SELECT count(*) INTO n_types FROM pg_type t
    JOIN pg_namespace ns ON ns.oid = t.typnamespace
   WHERE t.typtype = 'e' AND ns.nspname = 'public';
  SELECT count(*) INTO n_schema FROM information_schema.schemata
   WHERE schema_name = 'app';
  IF n_tables <> 0 OR n_types <> 0 OR n_schema <> 0 THEN
    RAISE EXCEPTION 'DOWN FAIL: 残留 tables=% types=% app_schema=%',
                    n_tables, n_types, n_schema;
  END IF;
  RAISE NOTICE 'DOWN PASS: public 无表、无枚举、app schema 已撤';
END \$\$;"

step "二次 up（验证可重复执行）"
run_file "$MIG/001_init_schema.sql"
run_file "$MIG/002_model_stage_guard.sql"

step "二次 up 后重跑断言 A+B"
run_file "$HERE/001_002_assertions.sql"

step "二次 up 后重跑断言 C+D"
run_file "$HERE/001_002_rls_assertions.sql"

step "二次 up 003_datahub_event_store"
run_file "$MIG/003_datahub_event_store.sql"

step "二次 up 后重跑断言 E+F"
run_file "$HERE/003_assertions.sql"

step "二次 up 后重跑断言 G+H"
run_file "$HERE/003_rls_assertions.sql"

step "二次 up 004_experiment_state_log"
run_file "$MIG/004_experiment_state_log.sql"

step "二次 up 后重跑断言 I+J"
run_file "$HERE/004_assertions.sql"

step "二次 up 后重跑断言 K+L"
run_file "$HERE/004_rls_assertions.sql"

step "二次 up 005_model_artifact"
run_file "$MIG/005_model_artifact.sql"

step "二次 up 后重跑断言 M"
run_file "$HERE/005_assertions.sql"

step "二次 up 后重跑断言 N+O"
run_file "$HERE/005_rls_assertions.sql"

step "二次 up 006_recommendation_batch_code"
run_file "$MIG/006_recommendation_batch_code.sql"

step "二次断言 P（006）"
run_file "$HERE/006_assertions.sql"

printf '\n\033[32mMIGRATION VERIFY OK（up -> 断言 -> down -> up -> 断言）\033[0m\n'
