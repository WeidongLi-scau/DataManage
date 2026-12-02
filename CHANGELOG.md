# 变更日志

本文件记录 **DataManage（TeamInfo）** 的全部重要功能演进与问题修复，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [未发布]

### 高频操作打磨、网关限流优化与三层信息架构（Batch 4）
- **Nginx 网关方法级限流、无障碍 `429` 与耗时日志（Op 10）**：[`deploy/nginx.conf`](deploy/nginx.conf) 新增 `map $request_method $limit_post_key` 仅对 `POST` 限流 `/login/`、`/password/change/`、`/account/` 与 `/admin/`（完全放行 `GET`/`HEAD`），新增 `error_page 429 @rate_limited` 返回 Strict CSP（`style-src 'self'; script-src 'none'`）且复用 `app.css` `.error-state-panel` 的中文 UTF-8 `429` 错误页（带 `Retry-After: 60` 与 `Cache-Control: no-store`），并新增 `teaminfo_timing` 访问日志格式记录 `rt=$request_time` 与 `urt="$upstream_response_time"`（请求行仅记录 `$uri` 剥离查询令牌、不记录 Cookie/Authorization）；同步更新 `.github/workflows/ci.yml` 非 root CI Nginx 日志重写及 `test_nginx_edge.py` / `test_phase3_csp.py` 断言。
- **首页检索低延迟与已存筛选打磨（Op 1）**：在 [`library/services/search.py`](library/services/search.py) 与 [`library/views/search.py`](library/views/search.py) 为 Meilisearch 检索补充 `attributesToRetrieve: ["id"]`，在无仅限 DB 的精细书目条件时下推 `page`/`hitsPerPage=20` 分页、字段裁剪与哨兵转义高亮仅水合当页 20 条（免查 Postgres `extracted_text`），保留测试补丁与离线 Mock 完整回退；DB 回退摘要改用 `StrIndex` + `Substr` 窗口截取并在 `description`/`extra_metadata` 已命中时跳过正文查询，精简侧栏 `uploaders` 与 `extensions` 查询；前端移除 `[data-saved-presets]` 初始 `hidden` 展示空状态引导，将 `[data-save-preset]` 改为按 `current_filter_query` 门控（支持零结果守候筛选），统一 JS/无 JS `<details class="save-filter-disclosure">` 内联命名与 `重命名` 文案。
- **详情页按需关联候选（Op 2）**：在 `base.html` 写入 `teaminfo_has_js=1` 标识，[`library/views/materials.py`](library/views/materials.py) 在 JS 模式下且 `rel_q` 为空时跳过初始 30 条 `relation_candidates` 查询（[`workflows.js`](library/static/library/js/workflows.js) 在触发下拉时按需异步补全），无 JS 或带 `rel_q` 时保持 `<= 30` 精简候选下拉。
- **上传 N+1 消除与目录/成果快捷路径（Op 3 / Op 5 / Op 7）**：[`library/views/uploads.py`](library/views/uploads.py) 改用 `folder_choices` 单查询构建目录路径消除 N+1 并在上传/编辑分组复选框显示 `公开` / `受限私有` `.acl-badge`；[`library/views/directories.py`](library/views/directories.py) 与 [`directory.html`](templates/library/directory.html) 批量注入 `is_starred` / `is_previewable` 并通过 `.directory-file-actions` 集成在线预览、双模式星标与下载（390px 移动端零溢出）；[`library/views/workflows.py`](library/views/workflows.py) 与 [`publications.html`](templates/library/publications.html) 在成果列表「详情」与「下载」间补充可预览直达「预览」按钮。
- **最近动态查询优化与全路径星标（Op 6）**：[`library/views/workspace.py`](library/views/workspace.py) 重构 `workspace_recent` 以 `Exists` 半连接与裁剪 `select_related` 替代嵌套 `IN` 子查询，批量查询当前页 `is_starred` 并透传 `allowed_group_ids`；`material_star_toggle` 同时支持安全校验后的 `POST`/`GET` `next` 回跳，补齐 `home.html` 无 JS HTML5 `formaction` 星标按钮、`workspace_recent.html` 三段列表内联 `[data-star-form]` 星标（`workflows.js` 同步 `.is-starred` / `aria-label` / `title`）及 `workspace_starred.html` 空状态引导文案。
- **三层导航信息架构与后台筛选增强（Op 8）**：将 `base.html` 侧栏与命令面板拆分为**工作区**、**协作与工具**（专题合集、Agent 与 Skill、使用教程；命令面板含个人设置）与**系统治理**（按 `can_access_recycle_bin` 与 `is_staff` 门控回收站、系统状态、审计日志中心与系统管理）；`/manage/users/` 新增不突破 10 次查询预算的 `?role=` / `?status=` 服务端过滤并保持分页与吊销回跳；`/manage/groups/` 成员与负责人复选框区通过 `ui-controls.js` 新增纯 JS 本地搜索过滤（`aria-live="polite"` 匹配计数，100% 无 JS 兼容）；同步更新 `DESIGN.md`、`docs/technical/` 与站内 `docs/guide/`。
- **回归测试补强**：新增 [`library/tests/test_batch4_polish.py`](library/tests/test_batch4_polish.py)（10 项单元与性能/XSS/ACL 测试）与 [`tests/e2e/test_batch4_e2e.py`](tests/e2e/test_batch4_e2e.py)（Playwright 浅/深色、390px 移动端、无 JS、`axe-core` WCAG 2.2 AA 与 Strict CSP 回归），总计 `404` 项 Django 单测、双模式 `368` 项 E2E。

### Agent 令牌分组收窄、改密吊销、`PERMISSION_DENIED` 与 CLI 完善（Batch 3）
- **PAT 按组收窄（`PersonalAccessToken.allowed_groups`，迁移 `0014`）**：新增可空多对多字段 `allowed_groups`（空集向后兼容继承账号全部已授权分组；非空则在所有 `/api/v1/` 读/写/检索/查重/目录/合集/关联/批注/BibTeX 端点严格取有效交集，并在管理员短路前优先校验，含排除未勾选的 `is_public` 分组及分组停用后 fail-closed）；在 `/account/` 与 `/account/agent-skill/` 提供 100% 无 JS 复选框、创建回显、`token.create` `allowed_group_ids` 审计与 `/manage/users/` 令牌分组徽章展示。
- **改密与重置密码吊销 PAT**：管理员重置成员密码（`reset_member_password`）在事务锁内自动强制吊销目标账号全部有效 PAT 并写入 `token.force_revoke` 与结构化 `account.password.reset` 审计日志；`TeamInfoPasswordChangeForm` 在 `/account/` 与 `/password/change/` 新增默认勾选的无 JS 复选框「同时吊销所有现有 Agent 访问令牌（推荐）」（取消勾选或旧式缺省字段均正确区分），记录结构化审计差异。
- **`403 PERMISSION_DENIED` 与 `SCOPE_INSUFFICIENT` 语义分离**：在 `ERROR_STATUS_MAP` 与 OpenAPI `ErrorEnvelope` 新增 `PERMISSION_DENIED`（403），将 `library/api/views_write.py`（33 处）与 `library/middleware.py` 的对象/分组/角色拒绝统一为 `PERMISSION_DENIED`，保留 `SCOPE_INSUFFICIENT` 专用于缺失 PAT 权限域。
- **`/api/v1/me/` 分组角色与能力自省**：每个 `accessible_groups` 条目新增 `role`（`staff` > `manager` > `member` > `public`）、`can_create` 与 `can_manage_folders`，`token` 块新增 `is_group_scoped` 与 `allowed_group_ids`。
- **Skill、CLI 与文档同步**：修复 `agent_skill.html`、`SKILL.md`（保持 `< 500` 词）、`references/*.md` 与 `docs/guide/` 中的 CLI 路径为已安装路径 `~/.agents/skills/teaminfo-library/scripts/teaminfo_cli.py`（附 Windows `%USERPROFILE%` 说明）；`teaminfo_cli.py` 新增独立 `check-hash` 子命令、`--confirm-public` 参数（`upload`/`update`/`organize`/`bib-import`）以及 `PERMISSION_DENIED` 与 `SCOPE_INSUFFICIENT` 人性化提示。
- **回归测试补强**：新增 [`library/tests/test_batch3_agent_hardening.py`](library/tests/test_batch3_agent_hardening.py)（13 项单元与 CLI 集成测试）与 [`tests/e2e/test_batch3_e2e.py`](tests/e2e/test_batch3_e2e.py)（2 项全链路 E2E，覆盖无 JS、Strict CSP、`axe-core` 浅/深色 WCAG 2.2 AA 无障碍与 390px/320px 移动端零溢出，总计 `394` 项 Django 单测、双模式 `367` 项 E2E）。

### 权限语义统一、负责人管理边界、二次公开确认与结构化审计（Batch 2）
- **负责人语义统一（方案一）与管理后台对齐**：统一 `accessible_groups = members ∪ managers ∪ public` 并补全 `library/permissions.py` 与 `library/services/folders.py` 的 `user.is_active` / `group.is_active` 守卫；移除 `ArchiveGroupForm.clean()` 对 `managers ⊆ members` 的冲突限制；`ArchiveGroupForm` 候选人过滤 `is_active=True, is_superuser=False`（保留已有历史关联）；开放公共组名称/说明编辑并锁定 `is_public`/`is_active`/成员关系；`/manage/users/` 展示 `负责人` 徽章与完整生效访问权限（成员 + 负责人 + 公开）、`?q=` 纳入负责组检索、编辑页展示只读负责组面板并在取消仍负责组别成员身份时给出警告；`ArchiveGroupAdmin` 暴露 `managers` 并记录 `manager_ids`。
- **负责人组内管理边界与回收站对齐**：更新 `can_manage_material` 使非上传者负责人可在 `active_group_ids ⊆ managed_group_ids` 边界内编辑/移动/软删除组内资料与非空目录，严格拦截跨未负责分组资料；修正 `batch_folders` 原始 `.exclude(uploaded_by=...)` 检查并统一预取 `"groups"` 消除 N+1；向负责组负责人开放 `/recycle-bin/`、`recycle_bin_batch`（仅 `restore_materials`）、`restore_material` 与 `folder_restore`（严格过滤本负责组且排除跨未负责分组条目），永久彻底清理（`purge_materials`、`purge_folder`）保持 `is_staff`/`is_superuser` 专属。
- **`is_staff` 同级越权防护**：阻止非超级管理员 `is_staff` 在 `/manage/users/`、`/manage/users/<id>/reset-password/`、`/manage/users/<id>/revoke-tokens/` 与 `ManagedUserEditForm` 中修改、停用、重置密码或吊销其他 `is_staff` 账号的 PAT（保留同级只读展示与本人自编辑）。
- **私有资料公开二次确认**：在 Web（`upload`、`edit_material`、`publications_import_bib`、`bulk_materials`）与 `/api/v1/`（`upload`、`PATCH`、`batch-organize`、`import-bib`）新增 `confirm_public` 二次确认（已有私有资料转公开时触发，拥有私有组的账户上传/导入至公共组时触发），兼容 100% 无 JS `role="alert"` 校验与前端队列保留。
- **结构化改前/改后审计 Diff 与敏感键脱敏**：在 `library/services/audit.py` 新增 `build_audit_diff()` 与 `group.managers.update` 动作分类，扩展 `_SENSITIVE_AUDIT_KEYS` 并在 `_helpers._audit`/`audit` 与各写视图（成员、分组、合集、分类、期刊、资料、目录、批量操作、改密/重置）写入结构化 `before`/`after` 差异且严禁落盘密码/哈希/密钥。
- **回归测试补强**：新增 [`library/tests/test_batch2_permissions_and_audit.py`](library/tests/test_batch2_permissions_and_audit.py) 与 [`tests/e2e/test_batch2_e2e.py`](tests/e2e/test_batch2_e2e.py)（含无 JS、`upload-queue.js` 队列保留、Strict CSP、`axe-core` 浅/深色无障碍与 390px 移动端零溢出），总计 381 项 Django 单测、双模式 365 项 E2E。

### 安全加固与跨组权限展示隔离（Batch 1）
- **集中式可见标签与导出 ACL 过滤**：在 [`library/permissions.py`](library/permissions.py) 新增 `visible_group_id_set`、`visible_collection_id_set`、`managed_group_id_set`、`visible_material_groups`、`visible_material_collections` 与 `visible_collection_groups`，并在 [`library/templatetags/library_extras.py`](library/templatetags/library_extras.py) 提供基于 `render_context` 缓存的 `visible_groups`、`visible_collections`、`visible_collection_groups` 模板标签（零 N+1 查询，复用至 `library/api/serializers.py`）。
- **全面封堵 9 处跨组名称与参数推断泄露**：统一过滤首页检索卡片（`home.html`）、资料详情页（`detail.html` 项目组与合集标签）、我的星标（`workspace_starred.html`）、最近动态（`workspace_recent.html` 团队访问与团队更新）、批量整理确认页（`bulk_materials.html`）、成果 CSV/XLSX 导出（[`library/services/exports.py`](library/services/exports.py) 与 `workflows.py`）、专题合集管理表（`manage_collections.html`）、`/manage/collections/?q=` 跨组名称检索推断（[`library/views/management.py`](library/views/management.py)）以及首页 `/?group=` / `/?collection=` 未授权筛选推断（[`library/views/search.py`](library/views/search.py)）。
- **回归测试与安全运维文档**：新增 [`library/tests/test_acl_leak_prevention.py`](library/tests/test_acl_leak_prevention.py)（含零 N+1 查询断言）与 [`tests/e2e/test_acl_leak_e2e.py`](tests/e2e/test_acl_leak_e2e.py)（HTTP + Playwright + `axe-core` 无障碍/Strict CSP 回归，总计 369 项 Django 单测、双模式 363 项 E2E）；同步更新 [`docs/technical/deployment.md`](docs/technical/deployment.md)、[`SECURITY.md`](SECURITY.md)、[`docs/technical/architecture.md`](docs/technical/architecture.md) 与站内 [`docs/guide/`](docs/guide/README.md) 中的宿主机 POSIX ACL、`TRUSTED_PROXY_CIDRS`/`AGENT_API_ALLOWED_CIDRS` 与最小权限 Agent 账号指南。

## [2026-12-01] — 多类型科研档案体系、安全 ZIP 目录树预览与旧版 Office / 代码适配（M1–M6）

### 领域模型与元数据体系（M1 / M2）
- 扩展 `Material.RecordType` 至 7 类（保留 `material`/`publication`，新增 `patent`/`project`/`thesis`/`code_data`/`teaching`）并新增轻量 `Material.extra_metadata`（`JSONField`，迁移 `0013_record_types_extra_metadata_category_sort_relations`），配套声明式白名单模块 [`library/services/metadata_schemas.py`](library/services/metadata_schemas.py) 驱动详情页结构化属性卡片（冷存储路径与 SHA-256 等宽展示及一键复制）、上传/编辑动态联动表单（无 JS 下经语义化 `<details>` 全部可填提交）与 `/api/v1/` 读写及 OpenAPI 增量契约。
- 同步消除全站 6 处二分支 `RecordType` 硬编码（表单、日期落库与筛选、已存筛选默认命名、API 与模板），确保所有非论文类型均正确保存并筛选 `document_date`。
- 为 `MaterialCategory` 新增 `sort_order` 与 `description` 并按 `(sort_order, name)` 排序呈现；扩展 `MaterialRelation.RelationType` 至 10 类（新增学位论文↔代码/答辩、项目↔申报/合同/结项、专利↔论文/转让合同、课程↔考核材料）。

### 多格式安全预览与检索增强（M3 / M4 / M5 / M6）
- **安全只读 `.zip` 目录树预览与索引（M3）**：基于 Central Directory 只读元数据探查（零字节解压免疫 Zip Bomb），自动解码 Windows GBK/CP936 中文路径，纯 HTML 展示统计汇总、前 5 扩展名与最多 500 项清单表；后台任务安全提取路径清单与根目录有界 `ARCHIVE_README.md`/`README.md`（`<= 128 KiB`、压缩比 `<= 100`）进入 `extracted_text`；`preview_content` 严禁 inline 流式返回原始 `.zip` 二进制流。
- **MATLAB / BibTeX 与旧版/宏 Office 适配（M4）**：将 `.m`、`.bib` 纳入在线代码预览与全文索引（文本预览与抽取统一支持 UTF-8 / GB18030 回退解码，兼容 Windows GBK MATLAB 源码）；扩展 `.doc`/`.xls`/`.ppt`（OLE2 魔数校验）与 `.docm`（安全 OOXML ZIP 校验 + `word/document.xml` 直接 XML 抽取，规避 `python-docx` 拒绝宏文档主类型问题）的 LibreOffice 无头 PDF 转换与温和降级，补齐 `[data-ext]` 对 `m`/`docm`/`eps` 的微着色及 `/api/v1/capabilities/` 格式声明。
- **检索、跨类型年份筛选、Agent CLI 与后台 ACL 可视化（M5 / M6）**：Meilisearch 与 DB 回退检索按当前 `record_type` 严格作用域隔离扩展属性并纳入 `extra_metadata_text` 与多值数组 `effective_years`，消除切换 `record_type` 后的旧字段展示/检索/年份残留与双年份文档 Meilisearch/ORM 漏筛；同步升级 `skills/teaminfo-library/scripts/teaminfo_cli.py` 支持全部 7 类 `record_type`、10 类 `relation_type` 与 `--extra-metadata-json`；`/manage/groups/` 升级为「公开 / 受限私有」ACL 状态徽章并展示活跃资料数；全站界面与站内 `/guide/` 文案将「旧资料集合」统一升级为「专题合集」（路由与数据表 100% 向后兼容）。
- 新增 [`library/tests/test_system_adaptation.py`](library/tests/test_system_adaptation.py) 与 [`tests/e2e/test_system_adaptation_e2e.py`](tests/e2e/test_system_adaptation_e2e.py) 覆盖 M1–M6 单元、API、CLI、真实 `.docm`/GB18030、Playwright 浅/深色、移动端 390px、无 JS 与 `axe-core` WCAG 2.2 AA 回归（364 项 Django 单测、双模式 361 项 Playwright E2E）。

## [2026-11-30] — 全站前端界面与控件重构、CI 修复及回归验收

### 前端设计系统与控件重构
- **原生 `<select>` 渐进增强**：新增 [`library/static/library/js/ui-controls.js`](library/static/library/js/ui-controls.js) 与 `@supports (appearance: base-select)` 静态样式层，将全站 `<select>` 渐进封装为 ARIA `combobox`/`listbox` + `popover="auto"` 顶层浮层，采用 CSS Anchor Positioning（模块级 `CSSStyleSheet` + `document.adoptedStyleSheets`）及 `getBoundingClientRect()` 视口碰撞翻转回退；优雅渲染 `<optgroup>` 与 `" / "` 目录路径层级及单色勾选 SVG，为 `>= 8` 项与 8 个目录选择器内嵌实时搜索框（含 IME 与 `Escape` 防误关守卫），提供完整键盘导航及 `MutationObserver` 联动（`#search-group` ↔ `#search-folder`、`#rel-target-select`、上传队列）。
- **折叠交互、错误横幅与输入控件重塑**：统一全站 `<details>/<summary>` 幽灵胶囊与「更多筛选 · N」动态计数徽章；将 `.alert` 改为 CSS Grid + 单色状态 SVG 掩码并清除 `.alert ul.errorlist` 默认圆点与左缩进，修正 `.field:has(.field-error:not([hidden]))` / `.manage-checks:has(.field-error:not([hidden]))` 校验边框触发时机；实现 `appearance: none` 自定义矢量复选框（含 `:indeterminate` 与 `forced-colors` 兼容）；定制 `input[type="date"]` 外观、深色 `color-scheme` 对齐及本地日历 `[data-date-preset-group]` 快捷时间段（近 7 天 / 近 30 天 / 本年）；在 `detail.html` 与 `publications_import_bib.html` 引入 `.ui-file-picker` 拖拽选择框（展示文件名/大小及无 JS 回退，与 `/upload/` 队列解耦）。
- **全站页面视觉层次与微交互打磨**：登录/改密页将密码显隐按钮升级为预渲染单色眼睛 SVG（`[data-password-toggle]`）并优化卡片比例；首页 `/` 统一 6 列筛选器高度与间距、精简提示干扰、新增 7 类低饱和 `[data-ext]` 文件类型微着色、清晰目录路径面包屑与 `.card-actions` 快捷预览/星标操作（基于非嵌套表单 `[data-star-url]` + `library/views/search.py` 单次批量查询 `starred_ids`）并弱化重复「详情」文字；`directory.css` / `guide.css` / `manage.css` 补全 `@container` 响应式布局；`.preview-stage` 设置 `tabindex="0" role="region"`、`.image-preview img` 采用 `transform-origin: top left` 防左缘裁切；错误页 `403/404/500.html` 统一 `.error-code-badge`。

### CI 稳定性与测试基线
- 拆分零 Django 依赖的 [`tests/integration/test_nginx_edge.py`](tests/integration/test_nginx_edge.py) 并延迟 [`tests/integration/test_topology.py`](tests/integration/test_topology.py) 的 ORM/配置导入（同步更新 `.github/workflows/ci.yml` 与 `scripts/verify_topology.sh`），根治 `postgres-topology-integration` 独立 `unittest` 执行时的 `ImproperlyConfigured` 报错。
- 在 [`tests/e2e/a11y_axe.py`](tests/e2e/a11y_axe.py) 及 7 处内联 `window.axe.run()` 调用前统一等待有限时长 CSS 动画/过渡收敛（`WAIT_FOR_SETTLED_ANIMATIONS_JS`），并新增 `--border-control-hover` 令牌修正 `.button.primary.is-queue-empty:hover` 对比度，消除 `[upload-error-light]` 竞态失败。
- 新增 [`library/tests/test_ui_controls.py`](library/tests/test_ui_controls.py)（7 项单测）与 [`tests/e2e/test_ui_controls.py`](tests/e2e/test_ui_controls.py)（6 项 Playwright 回归），通过 `354` 项 Django 单测、双模式 `360` 项 Playwright E2E 及 `1440×900` 浅/深色与 `390×844` 深色改前/改后视觉走查。
- 固定 `compose.yaml` Docker Compose 子网避开 `172.16/12` 校园网段（`01f1191`）。

## [2026-11-30] — Agent API、跨平台 Skill、课题组手册、文档体系统一与 CI 修复

### AI Agent REST API（`/api/v1/`）与细粒度 PAT（L1）
- 新增 `PersonalAccessToken` 模型（`library/models.py`，迁移 `0012_personalaccesstoken`）：入库仅保存短前缀（`ti_pat_<8hex>`）与 SHA-256 `token_hash`，明文仅在创建时展示一次（`Cache-Control: private, no-store`），支持 `read` / `write` / `delete` 三级权限域（Web 表单默认仅勾选 `read`）。
- 实现严格的 Bearer 鉴权与安全护栏（`library/api/auth.py`）：拒绝 URL 查询令牌与 Session Cookie 回退，强制 `user.is_active=True` 与 `must_change_password=False`，支持 `AGENT_API_ALLOWED_CIDRS` 网段校验、单令牌限流（`429 RATE_LIMITED` + `Retry-After`）、`ArchiveGroup` 404 隐匿以及带 `source="agent_api"` 与 `token_prefix` 的全量审计落盘。
- 交付 28 条 `/api/v1/` 路由（37 个 HTTP 操作），覆盖能力自发现（`/capabilities/`、`/me/`、`/openapi.json`）、检索与 `fields` 裁剪、详情与三格式引用、全文分页切片（`offset`/`limit`）、`Range`/`X-Accel-Redirect` 下载、目录树、工作台、已存筛选、成果导出、SHA-256 查重、Multipart 上传（`dry_run`）、强制 `expected_updated_at` 乐观锁更新/替换（`409 CONFLICT_OPTIMISTIC_LOCK`）、原子批量整理（`batch-organize`）、目录/星标/批注/关联/`.bib` 导入，以及仅软删除与恢复（刻意不暴露永久清理接口）。
- 在 `/account/`、`/account/agent-skill/` 与管理员 `/manage/users/` 新增符合 Strict CSP 与 WCAG 2.2 AA 的 PAT 创建、查看与强制吊销界面。

### 零依赖 CLI 与跨平台 Skill（L2 / L3）
- 实现纯 Python 3.9+ 标准库 CLI [`skills/teaminfo-library/scripts/teaminfo_cli.py`](skills/teaminfo-library/scripts/teaminfo_cli.py)，支持环境变量 > `0600` 配置文件优先级、禁止命令行 `--token`、上传查重、`--dry-run` 预览、`--json`/`--table` 输出及稳定退出码（`0/2/3/4/5/6`）。
- 依 `/writing-skills` TDD 流程（RED → GREEN → REFACTOR）编写符合 `agentskills.io` 规范的 [`skills/teaminfo-library/SKILL.md`](skills/teaminfo-library/SKILL.md)（`< 500` 词）及 `references/` 速查文档。
- 实现三渠道单一事实源分发：`npx skills`、站内自托管离线包（`/account/agent-skill/bundle.{tar.gz,zip}`、`SHA256SUMS` 与 `install.{py,sh,ps1}`）及 `.claude-plugin/marketplace.json`，并在 `docs/technical/architecture.md` 定义薄 MCP Stdio 适配层扩展契约。

### 课题组使用手册、站内 `/guide/` 与文档体系重组
- 在 [`docs/guide/`](docs/guide/README.md) 新增 7 篇面向课题组成员与管理员的中文使用手册，并通过 `library/services/guide.py`、`library/views/guide.py`、`templates/library/guide.html` 与 `library/static/library/css/guide.css` 直接在站内 `/guide/` 渲染（`Markdown` + `nh3` 清洗、键盘可滚动表格/代码块、Strict CSP 与 WCAG 2.2 AA）。
- 统一整理项目文档体系为纯中文并消除重复：`docs/` 收拢为 `docs/README.md` + `guide/`、`technical/`（`architecture.md`、`deployment.md`）、`specs/` 三分区；移除重复的 `docs/agent-skill-guide.md` 与 `docs/design-system.md` 并分别吸收至 `docs/guide/`、`docs/technical/` 与根目录 `DESIGN.md`；根目录 `README.md`、`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md`、`CODE_OF_CONDUCT.md` 与 `DESIGN.md` 同步更新为简体中文。

### CI 与可靠性修复
- 修复 Meilisearch v1.x 异步创建同名索引抛出 `index_already_exists` 导致 `ensure_index()` 失败的问题，并修正 `taskUid == 0` 布尔假值判断。
- 在 `library/views/files.py` 中将无效 `Range`（`416`）校验前置至 `X-Accel-Redirect` 之前，防止 Nginx 错误处理丢弃 `Cache-Control: private, no-store`。
- 修复 `tests/integration/test_topology.py` 中失效的 `UploadBatch` 字段参数、消除 `tests/e2e/a11y_axe.py` 在 CSS 过渡动画未结束时的对比度采样竞态、修正 `tests/e2e/test_phase3_tier4_workloads.py` 跨午夜日期筛选对齐，并将 `.github/workflows/ci.yml` 升级至 Node 24 原生 `@v7` Actions。

## [2026-11-29] — 平台协同、多格式预览与治理升级（阶段二至阶段三，`8427e91`）

- **协同与学术工作台（`0009`–`0011`）**：新增星标（`StarredMaterial`）、最近访问（`RecentMaterialAccess`）、服务端同步筛选预设（`SavedFilter`）、版本批注（`MaterialAnnotation`）、双向关联（`MaterialRelation`）、乐观锁并发保护（`expected_updated_at` HTTP `409`）、带重复预警的批量 `.bib` 导入、GB/T 7714 / APA / BibTeX 引用导出，以及 PostgreSQL `pg_trgm` / `SearchVector` GIN 索引。
- **多格式安全预览与流式传输**：扩展在线预览至 `.jpg`/`.jpeg`/`.webp`、`.pptx`/`.xlsx`（LibreOffice→PDF）、`.md`（`nh3` 清洗）、`.csv` 及纯文本/代码；支持 RFC 9110 `Range`、`ETag`/`304` 与 Nginx `X-Accel-Redirect`。
- **治理、规模化与 Strict CSP**：新增 `/manage/audit/` 审计日志中心、`gc_storage` / `verify_storage`、`scripts/restore-check.sh`、`scripts/verify_topology.sh`、`scripts/benchmark_scale.py`、`/recycle-bin/` 与 `/manage/*` 服务端分页、分片上传队列、请求级 nonce `StrictCSPMiddleware`、模块化 CSS/JS、自托管 `axe-core` WCAG 2.2 AA 门禁以及容器拓扑集成测试。

## [2026-11-27] — 安全审计、体验优化与运维完备化

- 加固 `staff` 与 `superuser` 角色边界、登录限流（`TRUSTED_PROXY_CIDRS` + Nginx `limit_req`）、`ENABLE_HTTPS=1` 部署检查、规范 `select_for_update` 加锁顺序、消除 N+1 查询、新增 `/health/` 与 `/system/` 诊断、支持明暗/高对比度主题与 IME 安全快捷键、模块化拆分 `library/views/`、`library/services/` 与 `library/tests/`，并新增宿主机备份恢复脚本（`scripts/backup.sh`、`scripts/restore.sh`）。

## 早期里程碑（`main`）

- **`0dde804`（PR #2 — `codex/project-folder-library`）**：新增项目组内嵌套目录树（`Folder`）、保留层级的整文件夹上传、跨项目权限确认移动、批量目录操作/ZIP 下载、按批次回收恢复与目录树筛选（迁移 `0007`、`0008`）。
- **`c0783a2`（PR #1 — `codex/team-library-workflows`）**：新增多项目组授权（`ArchiveGroup.managers`）、旧资料集合、分类与期刊目录、`PublicationMetadata`/BibTeX 导入导出、`StoredFile` SHA-256 去重、上传批次跟踪、自有 `/manage/` 管理中心与本地 SQLite 开发模式。
- **`59d6d25`**：首个 MVP 版本上线（Django 5.2、PostgreSQL 18、Meilisearch、Redis/RQ、LibreOffice 预览、Nginx 与 Docker Compose）。
