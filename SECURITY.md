# 安全策略

## 1. 适用范围与威胁模型

DataManage（TeamInfo）面向受信任的课题组内网，或运行于已启用认证的 HTTPS 反向代理之后。网络层隔离（`LAN_BIND_IP`、`AGENT_API_ALLOWED_CIDRS`、Docker 内部 `backend` 网络）是纵深防御的一环，但绝不替代应用层身份认证、`ArchiveGroup` 授权校验与输入验证。

## 2. 受支持分支

| 分支 | 状态 | 说明 |
| :--- | :--- | :--- |
| `main` | 持续维护 | 生产基线分支 |
| `feat/*` 开发分支 | 开发中 | 合并至 `main` 前须完成评审与全量门禁校验 |

## 3. 报告安全漏洞

**切勿**在公开的 GitHub Issue 或 Pull Request 中披露安全漏洞。

请通过 GitHub Security Advisories 私密通道提交报告：
<https://github.com/WeidongLi-scau/DataManage/security/advisories/new>

报告时请尽量提供：

1. 受影响的路由、视图、API 端点、CLI 子命令或部署组件。
2. 触发所需的账户角色或 PAT 权限域（未登录、普通成员、项目组管理员、`staff`、`superuser` 或 `read`/`write`/`delete` PAT）。
3. 可复现的步骤或概念验证（请勿附带真实密钥、令牌或涉密文档）。
4. 影响面评估（越权读取、权限提升、拒绝服务或数据完整性破坏）。

## 4. 内置安全控制

- **Web 认证与密码生命周期**
  - 新建成员与管理员重置密码均采用 `secrets.token_urlsafe(18)` 生成，在 `Cache-Control: private, no-store` 响应中仅展示一次，不写入 `AuditLog`；管理员重置密码或在 `/manage/users/` 停用账号时均自动强制吊销目标账号全部有效 PAT（分别记录 `token.force_revoke` 与脱敏 `revoked_token_count`/`revoked_token_ids`/`revoked_token_prefixes`），用户自行修改密码时默认勾选同时吊销现有 PAT。
  - `PasswordChangeRequiredMiddleware` 强制 `UserAccountState.must_change_password=True` 的账号只能访问 `/password/change/`、`/logout/` 与 `/health/`；其中 `/health/`、`/favicon.ico` 与 `/api/v1/` 走零数据库/零会话快速通道，`/logout/` 保持状态计算以确保错误页隐藏导航，其余路径在非测试态经按 `user.pk` 隔离的 60 秒缓存加速并在 `UserAccountState` 变更及事务提交后立即失效。
  - `staff` 管理员不能修改、停用、重置密码或强制吊销 `superuser` 及其他同级 `is_staff` 账号的 PAT（仅 `superuser` 可管理其他管理员；`staff` 仍可编辑自身基础信息），不能提权为 `is_staff`，也不能停用自身账号。
  - 公共资料组采用发布与建目录分离模型：`can_publish_to_group` 允许活跃成员向启用的公共组发布/移动资料，而公共组内新建目录仍限于成员/负责人/管理员；将私有或无目录资料加入公共资料组，或拥有私有组权限的成员上传/移动/编辑/批量整理/导入至公共资料组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`），防止误公开内部资料。
  - Web 资料替换版本（`replace_material`）与编辑/目录重命名均支持 `expected_updated_at` 乐观锁并发冲突保护（HTTP `409` + 显式覆盖确认，冲突时中止事务且不写入孤儿文件）。
  - 登录限流默认限制单账号+IP `5` 次 / `300s`、单 IP `20` 次 / `300s`，仅采信 `TRUSTED_PROXY_CIDRS` 内的 `X-Forwarded-For`，并在 PostgreSQL 上对齐 `AuditLog.details` GIN 索引，与 Nginx 认证路由限流（`10r/m`）协同防护。
- **Agent REST API（`/api/v1/`）与个人访问令牌（PAT）**
  - 令牌格式为 `ti_pat_<8位十六进制前缀>_<随机密钥>`；数据库仅存 `prefix` 与 SHA-256 `token_hash`（常量时间比对），明文仅在创建时返回一次（`Cache-Control: private, no-store`）。单用户有效 PAT 上限为 `MAX_ACTIVE_PATS_PER_USER`（默认 `50`，在表单与模型事务行锁双重校验）。
  - `/api/v1/` 仅接受 `Authorization: Bearer <token>` 请求头，显式拒绝 `?token=` / `?access_token=` / `?api_key=` 查询参数，不回退 Session Cookie，并强制校验 `user.is_active=True` 与 `must_change_password=False`。
  - 所有端点逐一校验细粒度权限域（`read`、`write`、`delete`，Web 表单默认仅勾选 `read`）及可选 `allowed_groups` 分组收窄边界（空集兼容账号全部可访问分组，非空则对含 `staff`/`superuser` 在内的全部端点严格取有效交集且停用时 fail-closed）：缺少令牌权限域返回 `403 SCOPE_INSUFFICIENT`，缺少对象/分组角色权限或超出 `allowed_groups` 返回 `403 PERMISSION_DENIED`。
  - 支持在查库前按 `AGENT_API_ALLOWED_CIDRS` 校验来源网段、按来源 IP 拦截高频鉴权失败（`AGENT_API_IP_FAIL_LIMIT=30` / `60s`，达阈值后零数据库查询直接返回 `429 RATE_LIMITED`），并对每个有效令牌在权限域（`403 SCOPE_INSUFFICIENT`）与 HTTP 方法（`405 METHOD_NOT_ALLOWED`）拒绝之前统一执行单次计数独立速率限制（`429 RATE_LIMITED` + `Retry-After`）。`AgentAPIMiddleware` 与 Nginx `@api_rate_limited` 确保 `/api/v1/` 下所有错误（含 `400`/`401`/`403`/`404`/`405`/`413`/`429`/`5xx`）统一返回 JSON 错误信封。
  - 写操作（含 `PATCH /api/v1/materials/<id>/`、`PATCH /api/v1/folders/<id>/`、`PATCH /api/v1/annotations/<id>/` 与 `PATCH /api/v1/filters/saved/<id>/`）均在 `transaction.atomic()` + `select_for_update()` 事务锁内强制要求并校验 `expected_updated_at` 乐观锁（缺失或过期统一返 `409 CONFLICT_OPTIMISTIC_LOCK`）；API JSON/multipart 请求体显式拒绝 `\x00` 空字节（`400 VALIDATION_ERROR`），Web 表单/视图与 API `GET` 查询参数统一通过 `strip_nul` 清洗 `\x00` 防护 PostgreSQL 字符串异常；删除端点仅移入回收站，`/api/v1/` 永不暴露永久清理接口；所有写/删/下载动作记入 `AuditLog`（附 `source="agent_api"` 与 `token_prefix`）。
  - 站内 Skill 离线包（`/account/agent-skill/bundle.{tar.gz,zip}`、`SHA256SUMS`）仅由 `skills/teaminfo-library/` 确定性打包（`skill_bundle_available()` 校验 `SKILL.md`、`teaminfo_cli.py` 与 `teaminfo_mcp.py` 完整存在），严禁夹带任何用户令牌或配置文件。CLI（`teaminfo_cli.py`）禁止命令行传 `--token`、禁止通过 `301`/`302`/`303`/`307`/`308` HTTP 重定向外泄凭证（`UNSAFE_REDIRECT`）、支持 `--ca-bundle` / `TEAMINFO_CA_BUNDLE` 内部 CA 校验、采用有界连接池与受控 `429` 退避，并支持独立 `check-hash`、`upload --dry-run` 纯元数据预检、`--confirm-public` 与 POSIX `0600` 凭证写入。
  - 薄 MCP Stdio 适配层（`teaminfo_mcp.py`）仅通过 `stdin`/`stdout` 运行 JSON-RPC 2.0，严格委托 `teaminfo_cli.py --json`，在所有工具 Schema 中禁止定义 `token` 与 `hard_purge` 入参，批量写工具默认 `dry_run=true`，并对工具响应及错误输出中的 `ti_pat_*` 字面量强制脱敏；离线安装器（`install.py`）实施流式体积上限（离线包 `20 MiB`、能力接口 `1 MiB`）、防压缩炸弹/符号链接/路径穿越解压保护（`500` 文件/`32 MiB` 总量/`8 MiB` 单文件/压缩比 `<= 100`）、本地离线包强制 `SHA256SUMS` 校验（`SHA256_REQUIRED`）、非回环 `http://` 携带令牌校验拦截（`INSECURE_HTTP_WITH_TOKEN`，除非显式 `--allow-insecure-http`）、双向 `--check` 文件清单校验、Windows Junction 归属核验及多目标失败自动原子回滚，并由 CI 门禁自动复核。
- **权限边界与 404 隐匿**
  - `ArchiveGroup`（`is_active=True`、`user.is_active=True` 且用户为成员/负责人或组为公开组）是唯一授权边界；`MaterialCollection` 不扩展访问权限。
  - 项目负责人在其负责组内可管理及在回收站恢复非跨未负责分组的资料与目录，涉及跨未负责分组的资料须转由系统管理员处理；永久彻底清理仅限 `staff` / `superuser`。
  - 多组共享资料与跨组专题合集在所有 Web 页面（检索列表、详情、星标、最近动态、批量确认、`/manage/collections/` 表格与 `?q=` 分组检索）、首页 `?group=`/`?collection=` 参数校验及 CSV/XLSX 导出中，统一按 `accessible_groups(user)` / `accessible_collections(user)` / `manageable_groups(user)` 过滤可见分组与合集标签，不泄露私有或停用分组名称与存在性。
  - 未授权的资料、目录、批次、`/manage/`、`/system/` 与 `/api/v1/` 请求均返回 `404` 隐匿存在性；双向关联展示经 `accessible_materials(user)` 过滤。
  - 管理写操作（成员、分组及成员/负责人变更、合集、分类、期刊、资料与目录）均记录结构化 `before`/`after` 审计差异，并自动清洗 `password`、`password_hash`、`initial_password`、`token`、`raw_token`、`token_hash`、`secret` 等敏感键。
- **Strict CSP、Markdown 清洗与文件校验**
  - `StrictCSPMiddleware` 每请求生成随机 nonce（`script-src 'self' 'nonce-...'`、`style-src 'self'`、`object-src 'none'`、`base-uri 'none'`），并设置 `Referrer-Policy: same-origin`、`Permissions-Policy`、`COOP: same-origin`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`。所有模板零内联 `on*=` 与 `style=` 属性，所有前端 JS 零 `.style.*` / `setAttribute("style", ...)` / `.cssText` 写入并由回归测试静态强制扫描。
  - 上传文件保存在 Web 静态根目录之外的 `MEDIA_ROOT/objects/<2>/<sha256>`，校验文件魔数与结构：图片解析与缩略图生成（`validate_image_stream`、`render_image_thumbnail`）在解码前强制拦截超过 `25_000_000` 像素的图像头及 `DecompressionBombError`；`.docx` 解析前校验 ZIP 内 XML/rels 成员未压缩体积上限（`20 MiB`）、压缩比（`<= 100`）与 `<!DOCTYPE` / `<!ENTITY`（覆盖 UTF-8/UTF-16/UTF-32），并在 `1_000_000` 字符处流式早停；对 `READY` 状态图片在预览时跳过冗余二次全量像素解码以降低延迟。
  - Markdown 预览与站内 `/guide/` 均通过 `nh3` 白名单清洗 HTML，过滤脚本与非法协议链接。
  - 下载、预览与缩略图（`material_thumbnail` 同步执行 `check_preview_rate_limit`）强制 `Cache-Control: private, no-store`（缩略图写入 `MEDIA_ROOT/thumbnails/<2>/` 内容寻址磁盘缓存并由 `gc_storage` 治理），`304` 与 `429` 响应保留 `X-Content-Type-Options: nosniff` 与沙箱 CSP；`X-Accel-Redirect` 分流前处理无效 `Range`（`416`）；`preview_content` 附加沙箱 CSP `default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'`。
  - 物理存储垃圾回收（`library/services/storage_governance.py`）使用流式非跟随符号链接的 `os.walk(..., followlinks=False)` 遍历媒体目录（避免符号链接越界与全量内存列表膨胀），并在全部阶段调用 `unlink()` 删除候选孤儿文件前再次 `stat()` 复核 `st_mtime <= cutoff`，防止在扫描与清理窗口内被并发重写的新文件遭误删。
  - LibreOffice 转换隔离在 `worker` 多阶段镜像（`target: worker`）的非 root 容器（`appuser` UID `10001`）临时配置目录中；面向流量的 `web` 镜像（`target: web`）不安装 LibreOffice 与字体包，进一步收敛 Web 攻击面。
- **生产配置守卫**
  - `DJANGO_DEBUG` 默认 `0`；生产模式要求 `DJANGO_SECRET_KEY` 至少 50 字符且不含占位符。
  - `ENABLE_HTTPS=1` 自动启用 `SECURE_PROXY_SSL_HEADER`、`SECURE_SSL_REDIRECT`、`SESSION_COOKIE_SECURE`、`CSRF_COOKIE_SECURE` 与 `SECURE_HSTS_SECONDS`；`deploy/nginx.conf` 通过 `$teaminfo_forwarded_proto` `map` 仅透传合法 `https`/`http` 协议头（其余值回落 `$scheme`），消除外置 TLS 反代下的 301 重定向循环，同时保持单跳默认 `proxy_set_header X-Forwarded-For $remote_addr;` 防伪造，并支持通过可选挂载 `/etc/nginx/realip*.conf`（位于 `/etc/nginx/conf.d/*.conf` 之外以避免双倍加载）按 `EXTERNAL_PROXY_CIDR` 启用 `ngx_http_realip_module` 还原真实客户端 IP。
  - CSV 导出自动中和电子表格公式注入前缀（`=`、`+`、`-`、`@`、制表符、回车）。

## 5. 运维安全核对清单

- 限制 `.env` 权限（`chmod 600 .env`），禁止将 `.env` 或 `.env.local` 提交进版本库；多用户共享宿主机上收紧 `HOST_DATA_ROOT/files` POSIX ACL（`o::---`，仅保留 `u:10001:rwX` 与 Nginx `u:101:rX`）与 `.local-data/`（`go-rwx`），防止本地操作系统用户绕过应用隔离。
- 保持 `LAN_BIND_IP` 绑定在 `127.0.0.1` 或课题组内网网卡，禁止向宿主机暴露 PostgreSQL、Redis 或 Meilisearch 端口。
- 经由非信任网络访问时，在 Nginx 前置 TLS 终结代理并配置 `ENABLE_HTTPS=1`、`CSRF_TRUSTED_ORIGINS` 与 `TRUSTED_PROXY_CIDRS`；多跳外置反代如需 Nginx 限流识别真实客户端 IP，可额外挂载 `/etc/nginx/realip.conf`（由 `deploy/nginx.conf` 顶层 `include /etc/nginx/realip*.conf;` 加载）。
- 建议为自动化 Agent 分配独立的非 `staff` 最小权限专用账号与带有效期的 PAT，按需配置 `AGENT_API_ALLOWED_CIDRS` 限定调用网段（`compose.yaml` 默认 `TRUSTED_PROXY_CIDRS` 已收窄为 `127.0.0.1/32,10.250.10.0/24` 以防 `X-Forwarded-For` 伪造，启用外置反代时仅追加反代节点 IP）；多 Worker 生产部署建议启用共享 Redis 缓存（`REDIS_CACHE_URL` 或自动派生 `/1`）以统一限流计数。
- 成员离组或工作站遗失时，立即在 `/manage/users/` 停用账号（将自动吊销全部有效 PAT）或强制吊销名下 PAT。
- 定期使用 `scripts/restore.sh --dry-run` 或 `scripts/restore-check.sh` 演练备份恢复；两者共享 `scripts/_archive_verify.sh`，在解压前通过 `tar -tv[z]f` 强制拒绝符号链接、硬链接、设备文件、FIFO、`..` 路径穿越及反斜杠路径，并强制校验 `SHA256SUMS` 完整覆盖 `metadata.txt`、数据库载荷与媒体归档。`scripts/backup.sh` 与 `scripts/restore.sh` 采用命令级环境变量 `PGPASSWORD="$DATABASE_PASSWORD" docker compose ... exec -T -e PGPASSWORD ...` 透传数据库口令（禁止 `export PGPASSWORD` 到父 Shell 环境，也不在命令行参数暴露 `-e PGPASSWORD="$DATABASE_PASSWORD"` 以防止 `ps` 进程列表泄漏），对 SQLite 路径参数通过 `sqlite_quote_dot_arg` 转义，并通过临时文件 `.tmp` + `mv -f` 原子落盘归档与 `.sha256` 校验文件；`scripts/restore.sh` 解包媒体归档时强制附加 `--no-same-owner --no-same-permissions`，并在替换目标 `files/` 目录时通过 `.pre-restore-*`（`PRE_RESTORE_MEDIA`）与 `EXIT` 陷阱保障异常时自动回滚。
