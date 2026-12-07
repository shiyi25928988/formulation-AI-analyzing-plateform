# -*- coding: utf-8 -*-
"""data-hub-svc：把 B05 的内存替身换成真 PostgreSQL 的可运行实现（R3.3）。

模块划分（依赖方向单向，§18.1）：

    mapping    表列映射与行转换（纯函数，零依赖）
    events     §16.4 事件信封构造 + 运行时 payload 契约校验
    pg_store   PostgreSQL 存储适配层（依赖 psycopg，仅启用时需要）
    rule_repo  quality_rule 落表：规则集 ↔ 表行
    service    标准库 http.server 的最小可运行 API

设计立场：
  * 现有七套件全部零第三方依赖，本模块不破坏这一点——psycopg 为**可选**依赖，
    仅在构造 ``PostgresStore`` 时导入；单元测试用假连接，不需要 psycopg。
  * 行键名与 001/003 的列名逐字对齐，不做隐式改名；主数据（tenant / project /
    material）按 ``code`` 解析为 uuid，契约里的 ``T-0001`` / ``SNP-…`` 是 code。
  * RLS 由 ``app.tenant_id`` 会话变量驱动（§18.3），本层只负责设置上下文，
    不做应用层租户过滤——过滤是数据库的职责，应用层重复实现会掩盖策略失效。
"""
