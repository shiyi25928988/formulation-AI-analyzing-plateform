# 迁移执行验证（`db/migrations/verify/`）

把「001/002 能否在真实 PostgreSQL 上无错执行、干净回滚、且触发器与 RLS 真正生效」
固化为可复跑的命令。**静态校验不能替代实机执行**——本目录就是为补上这一环而建。

## 一条命令

```bash
bash db/migrations/verify/run_verify.sh                          # Docker 一次性容器
PG_IMAGE=pgvector/pgvector:pg16 bash db/migrations/verify/run_verify.sh   # 指定镜像
DATABASE_URL=postgres://... bash db/migrations/verify/run_verify.sh      # 已有 PG 实例
```

流程：`up 001 → up 002 → 断言 A+B → 断言 C+D → down 002 → down 001 → 验证 down 干净
→ 二次 up 001/002 → 重跑断言 A+B / C+D`。退出码 0 = 全通过。

## 断言分组（22 项）

| 组 | 文件 | 覆盖 |
|---|---|---|
| A 结构口径 | `001_002_assertions.sql` | 24 张表 / 10 枚举 / 九态·五阶段·三级·三档口径 / 20 张表 FORCE RLS / 4 触发器 / 3 组角色 NOLOGIN / 3 分区 |
| B 状态机与追加写 | `001_002_assertions.sql` | `formula_version` 与 `audit_event` 追加写；`experiment` 九态（强制 RECOMMENDED 起步、跳态被拒、合法全链路、QC 不过进 REJECTED、终态不可回退）；`model_registry` T0 起步 + T1–T5 白名单（跳级与回退均被拒）；分区路由（月度 + default 兜底） |
| C RLS 隔离 | `001_002_rls_assertions.sql` | 无上下文读不到行；租户内只读本租户；跨租户 INSERT 被 WITH CHECK 拒；上下文切换可见性随之切换；`audit_event` 仅 SELECT/INSERT 策略 |
| D 角色权限 | `001_002_rls_assertions.sql` | `adhe_ml_training` / `adhe_app_ro` 写入被拒；训练角色读取仍受 RLS 约束（未绕过）；`adhe_app_rw` 同租户可写 |

## 两条容易踩的坑（已在文件内注释）

1. **superuser 绕过 RLS** —— C/D 组必须 `SET ROLE` 到非超管组角色后再断言，否则验证的是
   「什么都不生效」。`SET ROLE` / `SET app.tenant_id` 一律放在 psql 顶层：plpgsql 子事务
   回滚会撤销块内的 SET。
2. **分区表触发器会被克隆** —— `audit_event_append_only` 在 `pg_trigger` 中出现 4 次
   （父表 + 3 分区），A4 统计须加 `NOT relispartition`。

## 夹具纪律（数据红线）

夹具为合成占位：租户 `T-VERIFY-A/B`、项目 `P-VERIFY-*`、UUID 全零前缀（`...000a` / `...000b`），
**不含任何真实配方、实测值或密钥**。`ci.yml` 的 `redline` job 会扫描受控文件。

## CI

`.github/workflows/ci.yml` 的 `migrations` job 以 `postgres:16-alpine` 持续跑本脚本。
