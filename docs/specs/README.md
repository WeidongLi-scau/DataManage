# 历史需求与技术规格归档

本目录保留 **DataManage（TeamInfo）** 早期 MVP 及 PR #1、PR #2 阶段的原始中文需求与设计文档，仅供设计溯源参考。

> **重要提示**：这些历史文档中的部分内容已被后续安全加固、前端无障碍重构、Agent API 与 Skill 体系以及代码模块化所替代。日常使用、开发、部署与架构规范请以现行权威文档为准：
> - 课题组使用手册（含 AI Agent 与 Skill 教程）：[`../guide/README.md`](../guide/README.md)（系统内 `/guide/`）
> - 系统架构说明：[`../technical/architecture.md`](../technical/architecture.md)
> - 部署与运维指南：[`../technical/deployment.md`](../technical/deployment.md)
> - 设计系统与前端规范：[`../../DESIGN.md`](../../DESIGN.md)
> - 项目总览：[`../../README.md`](../../README.md)

## 文档索引与演进对照

| 文档 | 引入提交 / PR | 文档日期 | 覆盖范围 | 已过时或被替代的条目 |
| :--- | :--- | :--- | :--- | :--- |
| [`需求说明书.md`](需求说明书.md) | `59d6d25`（首次提交） | 2026-11-24 | 初始 MVP 功能与非功能需求（20 人课题组、100 MB/文件、PDF/DOCX/PNG 预览、无 OCR 文本抽取、审计日志） | “移动端适配可作为增强项”已被完整的响应式容器表格与无障碍重构替代；“暂不建设备份与恢复功能”已被 [`scripts/backup.sh`](../../scripts/backup.sh) 与 [`scripts/restore.sh`](../../scripts/restore.sh) 替代。 |
| [`技术方案与部署说明.md`](技术方案与部署说明.md) | `59d6d25`（首次提交） | 2026-11-24 | 初始 Docker Compose 架构、`/srv/teaminfo/` 持久化布局与安全假设 | 指示在 `/admin/` 创建用户与分组（日常管理已迁至 **`/manage/`**）；`originals/`+`previews/` 布局已演进为 `StoredFile`（`objects/<2>/<sha256>`）去重对象与 `previews/`；硬编码镜像源已被 `Dockerfile` 构建参数替代。 |
| [`功能优化需求说明书.md`](功能优化需求说明书.md) | `c0783a2`（PR #1 `codex/team-library-workflows`） | 2026-11-24（v1.1） | 多分组 `ArchiveGroup` 授权边界、`MaterialCollection`（仅组织维度）、`MaterialCategory`、`StoredFile` SHA-256 去重、`UploadBatch`、`PublicationMetadata`/`Journal`/BibTeX、自有 `/manage/` 中心 | PR #2 引入 `Folder` 成为主要目录归档层级（`MaterialCollection` 保留为兼容组织维度）；桌面端窄窗假设已扩展为完整的明暗主题与移动触控无障碍适配；**负责人语义已统一为方案一**（`accessible_groups = members ∪ managers ∪ public`，`managers` 隐式拥有所属分组访问与组内非跨无权组资料/目录管理及回收站恢复权，不再要求 `managers ⊆ members`，永久彻底清理仍限管理员；普通 `is_staff` 不可修改其他同级 `is_staff`）；Agent PAT 新增 `allowed_groups`（`0014`）分组收窄、改密/重置吊销 PAT 与 `403 PERMISSION_DENIED` 语义区分。 |
| [`功能优化技术方案.md`](功能优化技术方案.md) | `c0783a2`（PR #1 `codex/team-library-workflows`） | 2026-11-24（v1.0） | 数据模型、本地 SQLite 与同步处理模式、Meilisearch 索引结构 | 文中规划的 `services/collections.py`、`services/processing.py`、`forms/`、`library/bibliography.py` 未按原名拆分，实际模块布局见 [`architecture.md`](../technical/architecture.md)；Meilisearch 文档实际发送字符串型 `tags` 并包含 `folder_id`、`uploaded_by_id`；“无备份功能”描述已过时；文末“集合负责人/成员”表述已收敛为方案一（`/manage/groups/` 与 Django Admin 均暴露 `managers` 且允许编辑公共组名称/说明）。 |
| [`目录管理实施说明.md`](目录管理实施说明.md) | `0dde804`（PR #2 `codex/project-folder-library`） | 2026-11-26 | 项目空间与嵌套 `Folder` 目录树（迁移 `0007`/`0008`）、`待整理资料` 回退目录、同级大小写不敏感唯一性、跨项目移动、目录批量操作与 ZIP 下载、2048 字符 / 20 层路径限制 | “鼠标悬停 `title` 查看完整路径”已改为可换行、键盘友好的树形标签；最新测试覆盖规模见 [`../../README.md`](../../README.md)。 |

## 常见过时描述速查

- **创建成员与项目分组**：请使用 **`/manage/`**（不要按早期说明使用 `/admin/`）。
- **视图与服务模块路径**：`library/views.py` 等单文件已拆分为 `library/views/` 与 `library/services/`（保留 `library/search.py` 与 `library/tasks.py` 兼容垫片）。
- **备份与恢复**：使用 [`scripts/backup.sh`](../../scripts/backup.sh) 与 [`scripts/restore.sh`](../../scripts/restore.sh)（详见 [`deployment.md`](../technical/deployment.md)）。
