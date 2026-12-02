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
  - 新建成员与管理员重置密码均采用 `secrets.token_urlsafe(18)` 生成，在 `Cache-Control: private, no-store` 响应中仅展示一次，不写入 `AuditLog`；管理员重置密码时同时强制吊销目标账号全部有效 PAT（记录 `token.force_revoke` 与脱敏 `revoked_token_count`/`revoked_token_ids`/`revoked_token_prefixes`），用户自行修改密码时默认勾选同时吊销现有 PAT。
  - `PasswordChangeRequiredMiddleware` 强制 `UserAccountState.must_change_password=True` 的账号只能访问 `/password/change/`、`/logout/` 与 `/health/`。
  - `staff` 管理员不能修改、停用、重置密码或强制吊销 `superuser` 及其他同级 `is_staff` 账号的 PAT（仅 `superuser` 可管理其他管理员；`staff` 仍可编辑自身基础信息），不能提权为 `is_staff`，也不能停用自身账号。
  - 将私有资料加入公共资料组，或拥有私有组权限的成员上传/导入至公共资料组时，Web 与 `/api/v1/` 均强制要求显式二次确认（`confirm_public`），防止误公开内部资料。
  - 登录限流默认限制单账号+IP `5` 次 / `300s`、单 IP `20` 次 / `300s`，仅采信 `TRUSTED_PROXY_CIDRS` 内的 `X-Forwarded-For`，并与 Nginx 认证路由限流（`10r/m`）协同防护。
- **Agent REST API（`/api/v1/`）与个人访问令牌（PAT）**
  - 令牌格式为 `ti_pat_<8位十六进制前缀>_<随机密钥>`；数据库仅存 `prefix` 与 SHA-256 `token_hash`（常量时间比对），明文仅在创建时返回一次（`Cache-Control: private, no-store`）。
  - `/api/v1/` 仅接受 `Authorization: Bearer <token>` 请求头，显式拒绝 `?token=` / `?access_token=` / `?api_key=` 查询参数，不回退 Session Cookie，并强制校验 `user.is_active=True` 与 `must_change_password=False`。
  - 所有端点逐一校验细粒度权限域（`read`、`write`、`delete`，Web 表单默认仅勾选 `read`）及可选 `allowed_groups` 分组收窄边界（空集兼容账号全部可访问分组，非空则对含 `staff`/`superuser` 在内的全部端点严格取有效交集且停用时 fail-closed）：缺少令牌权限域返回 `403 SCOPE_INSUFFICIENT`，缺少对象/分组角色权限或超出 `allowed_groups` 返回 `403 PERMISSION_DENIED`。
  - 支持在查库前按 `AGENT_API_ALLOWED_CIDRS` 校验来源网段，并对每个令牌施加独立速率限制（`429 RATE_LIMITED` + `Retry-After`）。
  - 写操作强制要求 `expected_updated_at` 乐观锁（冲突返 `409 CONFLICT_OPTIMISTIC_LOCK`）；删除端点仅移入回收站，`/api/v1/` 永不暴露永久清理接口；所有写/删/下载动作记入 `AuditLog`（附 `source="agent_api"` 与 `token_prefix`）。
  - 站内 Skill 离线包（`/account/agent-skill/bundle.{tar.gz,zip}`、`SHA256SUMS`）仅由 `skills/teaminfo-library/` 确定性打包，严禁夹带任何用户令牌或配置文件；CLI（`teaminfo_cli.py`）禁止命令行传 `--token`，支持独立 `check-hash` 预检与 `--confirm-public` 显式公开确认，并以 `0600` 权限写入 POSIX 凭证文件。
- **权限边界与 404 隐匿**
  - `ArchiveGroup`（`is_active=True`、`user.is_active=True` 且用户为成员/负责人或组为公开组）是唯一授权边界；`MaterialCollection` 不扩展访问权限。
  - 项目负责人在其负责组内可管理及在回收站恢复非跨未负责分组的资料与目录，涉及跨未负责分组的资料须转由系统管理员处理；永久彻底清理仅限 `staff` / `superuser`。
  - 多组共享资料与跨组专题合集在所有 Web 页面（检索列表、详情、星标、最近动态、批量确认、`/manage/collections/` 表格与 `?q=` 分组检索）、首页 `?group=`/`?collection=` 参数校验及 CSV/XLSX 导出中，统一按 `accessible_groups(user)` / `accessible_collections(user)` / `manageable_groups(user)` 过滤可见分组与合集标签，不泄露私有或停用分组名称与存在性。
  - 未授权的资料、目录、批次、`/manage/`、`/system/` 与 `/api/v1/` 请求均返回 `404` 隐匿存在性；双向关联展示经 `accessible_materials(user)` 过滤。
  - 管理写操作（成员、分组及成员/负责人变更、合集、分类、期刊、资料与目录）均记录结构化 `before`/`after` 审计差异，并自动清洗 `password`、`password_hash`、`initial_password`、`token`、`raw_token`、`token_hash`、`secret` 等敏感键。
- **Strict CSP、Markdown 清洗与文件校验**
  - `StrictCSPMiddleware` 每请求生成随机 nonce（`script-src 'self' 'nonce-...'`、`style-src 'self'`、`object-src 'none'`、`base-uri 'self'`），并设置 `Referrer-Policy: same-origin`、`Permissions-Policy`、`COOP: same-origin`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`。所有模板零内联 `on*=` 与 `style=` 属性。
  - 上传文件保存在 Web 静态根目录之外的 `MEDIA_ROOT/objects/<2>/<sha256>`，校验文件魔数与结构（含 Office 压缩炸弹防护）。
  - Markdown 预览与站内 `/guide/` 均通过 `nh3` 白名单清洗 HTML，过滤脚本与非法协议链接。
  - 下载与预览强制 `Cache-Control: private, no-store` 与 `X-Content-Type-Options: nosniff`，并在 `X-Accel-Redirect` 分流前处理无效 `Range`（`416`）；`preview_content` 附加沙箱 CSP `default-src 'none'; frame-ancestors 'self'; object-src 'none'; base-uri 'none'`。
  - LibreOffice 转换运行于非 root 容器（`appuser` UID `10001`）的隔离临时配置目录。
- **生产配置守卫**
  - `DJANGO_DEBUG` 默认 `0`；生产模式要求 `DJANGO_SECRET_KEY` 至少 50 字符且不含占位符。
  - `ENABLE_HTTPS=1` 自动启用 `SECURE_PROXY_SSL_HEADER`、`SECURE_SSL_REDIRECT`、`SESSION_COOKIE_SECURE`、`CSRF_COOKIE_SECURE` 与 `SECURE_HSTS_SECONDS`。
  - CSV 导出自动中和电子表格公式注入前缀（`=`、`+`、`-`、`@`、制表符、回车）。

## 5. 运维安全核对清单

- 限制 `.env` 权限（`chmod 600 .env`），禁止将 `.env` 或 `.env.local` 提交进版本库；多用户共享宿主机上收紧 `HOST_DATA_ROOT/files` POSIX ACL（`o::---`，仅保留 `u:10001:rwX` 与 Nginx `u:101:rX`）与 `.local-data/`（`go-rwx`），防止本地操作系统用户绕过应用隔离。
- 保持 `LAN_BIND_IP` 绑定在 `127.0.0.1` 或课题组内网网卡，禁止向宿主机暴露 PostgreSQL、Redis 或 Meilisearch 端口。
- 经由非信任网络访问时，在 Nginx 前置 TLS 终结代理并配置 `ENABLE_HTTPS=1`、`CSRF_TRUSTED_ORIGINS` 与 `TRUSTED_PROXY_CIDRS`。
- 建议为自动化 Agent 分配独立的非 `staff` 最小权限专用账号与带有效期的 PAT，按需配置 `AGENT_API_ALLOWED_CIDRS` 限定调用网段（同时将 `TRUSTED_PROXY_CIDRS` 收窄至实际反代网段以防 `X-Forwarded-For` 伪造）；多 Worker 生产部署建议启用共享 Redis 缓存以统一限流计数。
- 成员离组或工作站遗失时，立即在 `/manage/users/` 停用账号并强制吊销全部 PAT。
- 定期使用 `scripts/restore.sh --dry-run` 或 `scripts/restore-check.sh` 演练备份恢复。
