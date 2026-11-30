# 贡献指南

感谢参与 DataManage（TeamInfo）的研发与维护。所有参与者均需遵守 [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md)。

> **开源协议提示**：`License: Pending maintainer selection.` 本仓库尚未确定正式开源许可证；如所在机构对贡献授权有明确要求，请在提交大规模改动前先与维护者确认。

## 1. 仓库结构与文档约定

完整模块分层与领域不变量见 [`docs/technical/architecture.md`](docs/technical/architecture.md)，文档总导航见 [`docs/README.md`](docs/README.md)。开发过程中应遵循以下兼容性红线：

- **路由与模板稳定**：不要随意重命名 `library/urls.py` 中既有的 URL 名称，或移动 `templates/library/` 下已有模板路径。
- **向后兼容垫片**：保留 `library/tasks.py` 与 `library/search.py` 的兼容导出，除非同步迁移所有 RQ Worker 队列任务路径与测试补丁。
- **零外部依赖 CLI 与安装器**：`skills/teaminfo-library/scripts/teaminfo_cli.py` 与 `install.py` 必须仅使用 Python 3.9+ 标准库，绝不接受命令行明文 `--token` 参数。
- **黑盒 E2E 隔离**：`tests/e2e/` 仅允许通过 HTTP、Playwright、CLI 子进程以及 `library.models` 准备与断言数据，禁止直接导入 `library.views`、`library.services`、`library.forms` 或 `library.permissions`。
- **文档单一事实源**：新增或修改功能时，按受众同步更新对应权威文档（成员操作改 `docs/guide/`、架构与接口改 `docs/technical/architecture.md`、环境变量与运维改 `docs/technical/deployment.md`、前端样式改 `DESIGN.md`），避免在不同文档中复制同一份说明。

## 2. 开发环境搭建

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
cp .env.local.example .env.local
bash run-local.sh
```

严禁将 `.env`、`.env.local`、`.local-data/`、`data/`、`backups/`、数据库文件、PAT 明文令牌或私有测试文件提交进 Git。

## 3. 编码、前端与安全规范

- **Python / Django**：遵守 `pyproject.toml` 中的 Ruff 规则（`E`、`F`、`W`、`I`、`UP`、`B`、`DJ`，行宽 `120`）。改动模型后必须确保 `manage.py makemigrations --check --dry-run` 通过且无遗漏迁移。
- **权限与数据边界**：始终在服务端校验 `ArchiveGroup` 权限并对未授权资源返回 `404`；敏感响应与 `/api/v1/` 保持 `Cache-Control: private, no-store`；`/api/v1/` 严禁暴露回收站永久清理接口；事务加锁遵循 `ArchiveGroup` → `Folder` → `Material` → `MaterialVersion` 顺序。
- **前端与无障碍**：遵循 [`DESIGN.md`](DESIGN.md) —— 零内联 `on*=` 与 `style=` 属性（Strict CSP）、语义化 CSS Token 支持浅色/深色/高对比度模式、WCAG 2.2 AA 对比度、可键盘滚动的表格与代码块、无 JS 降级路径以及中文输入法（IME）组合输入保护。
- **Shell 脚本**：修改 `run-local.sh`、`scripts/*.sh` 或 `skills/teaminfo-library/scripts/install.sh` 后，使用 `bash -n`（POSIX 脚本另加 `sh -n`）检查语法。

## 4. 提交前完整验证命令

请在独立临时目录中执行以下全部验证，避免污染 `.local-data/` 或影响正在运行的本地服务：

```bash
TMP_TEST=$(mktemp -d) && trap 'rm -rf "$TMP_TEST"' EXIT
export SQLITE_PATH="$TMP_TEST/test.sqlite3" DATA_ROOT="$TMP_TEST/data" STATIC_ROOT="$TMP_TEST/static"

# 1. 代码风格、字节码编译与脚本语法检查
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m compileall -q config library tests skills
bash -n run-local.sh scripts/backup.sh scripts/restore.sh scripts/restore-check.sh scripts/verify_topology.sh skills/teaminfo-library/scripts/install.sh
sh -n skills/teaminfo-library/scripts/install.sh

# 2. Django 系统检查、HTTPS 部署检查、迁移一致性与静态资源收集
DJANGO_DEBUG=1 .venv/bin/python manage.py check
DJANGO_DEBUG=0 ENABLE_HTTPS=1 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  .venv/bin/python manage.py check --deploy --fail-level WARNING
DJANGO_DEBUG=1 .venv/bin/python manage.py makemigrations --check --dry-run
DJANGO_DEBUG=0 DJANGO_SECRET_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
  .venv/bin/python manage.py collectstatic --noinput --clear
test -f .env && docker compose config -q || (cp .env.example .env && trap 'rm -f .env' EXIT && docker compose config -q)

# 3. 单元测试（347 项）、双模式 Playwright E2E（各 354 项）与 Skill 发现校验
.venv/bin/python manage.py test -v 2
.venv/bin/python tests/e2e/run_e2e.py -v
.venv/bin/python tests/e2e/run_e2e.py --debug -v
npx --yes skills add . --list
```

## 5. 提交与 Pull Request 规范

- 提交信息采用 **Conventional Commits** 前缀（`feat(scope): ...`、`fix(scope): ...`、`refactor(scope): ...`、`docs: ...`、`test(scope): ...`、`ci(scope): ...`、`chore(scope): ...`）。
- 保持单次提交职责单一、可独立验证，提交 PR 时按 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) 完成核对。
- 缺陷反馈与需求建议请使用 [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/config.yml)；安全漏洞严禁在公开 Issue 中披露，请遵循 [`SECURITY.md`](SECURITY.md)。
