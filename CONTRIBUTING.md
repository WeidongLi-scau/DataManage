# 贡献指南

感谢参与 DataManage（TeamInfo）的研发与维护。所有参与者均需遵守 [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md)。

> **开源协议**：本项目采用 [MIT License](LICENSE) 开源授权，详情见 [`LICENSE`](LICENSE)。

## 1. 仓库结构与文档约定

完整模块分层与领域不变量见 [`docs/technical/architecture.md`](docs/technical/architecture.md)，文档总导航见 [`docs/README.md`](docs/README.md)。开发过程中应遵循以下兼容性红线：

- **路由与模板稳定**：不要随意重命名 `library/urls.py` 中既有的 URL 名称，或移动 `templates/library/` 下已有模板路径。
- **向后兼容垫片**：保留 `library/tasks.py` 与 `library/search.py` 的兼容导出，除非同步迁移所有 RQ Worker 队列任务路径与测试补丁。
- **零外部依赖 CLI 与安装器**：`skills/teaminfo-library/scripts/teaminfo_cli.py` 与 `install.py` 必须仅使用 Python 3.9+ 标准库，绝不接受命令行明文 `--token` 参数。
- **黑盒 E2E 隔离**：`tests/e2e/` 仅允许通过 HTTP、Playwright、CLI 子进程以及 `library.models` 准备与断言数据，禁止直接导入 `library.views`、`library.services`、`library.forms` 或 `library.permissions`。
- **文档单一事实源**：新增或修改功能时，按受众同步更新对应权威文档（成员操作改 `docs/guide/`、架构与接口改 `docs/technical/architecture.md`、环境变量与运维改 `docs/technical/deployment.md`、前端样式改 `DESIGN.md`），避免在不同文档中复制同一份说明。

### 维护站内手册

1. 先走一遍实际操作，记录入口、按钮名称、权限条件、成功标志和失败后的处理办法。修改 [docs/guide/](docs/guide/README.md) 中的原章节。
2. 每章只留一个一级标题，二、三级标题生成目录和 `#sec-N` 定位。尽量保留原有次序，避免已分享的链接跳到不同内容。跨章链接使用同目录文件名，站内渲染会自动转换。
3. 在 `library/services/guide.py` 核对章节摘要、适用对象和操作入口。新增章节时一并更新 `GUIDE_CHAPTERS`、总览与导航。不要复制另一份手册到模板里。
4. 按第 4 节做专项验证。登录测试站点打开 `/guide/`，搜索「回收站」，从结果跳到恢复步骤，再返回总览。检查手机目录、跨章链接和无脚本阅读。生产环境要重新构建并发布应用镜像才能看到改动。

## 2. 开发环境与文件整理

使用 Linux、Bash、Python 3.13。`requirements-dev.txt` 已包含运行依赖。

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-dev.txt
test -e .env.local || cp .env.local.example .env.local
```

按[本机启动步骤](README.md#快速开始)初始化管理员并启动。不要在生产工作区直接运行测试。

| 文件类别 | 如何处理 |
| --- | --- |
| `.env`、`.env.local`、密钥、访问令牌 | 仅保存在受控环境。修改配置说明时同步更新示例和部署指南。 |
| `data/`、`.local-data/`、数据库、附件和 `backups/` | 即使被 Git 忽略，也可能是唯一副本。不要用批量清理命令处理。 |
| `outputs/` | 本机报告和脱敏验证记录按轮次存放。保留既有引用，避免覆盖其他人的成果。 |
| Python、Ruff 缓存、测试截图和收集后的静态文件 | 优先写入本次的临时目录。清理前确认没有进程使用，保留原始静态资源。 |

`.gitignore` 控制未跟踪文件的显示，`.dockerignore` 控制镜像构建上下文。新增工具后分别核对这两份规则。提交前用 `git status --short`、`git diff --check` 和 `git diff --cached` 检查范围。

## 3. 编码、前端与安全规范

- **Python / Django**：遵守 `pyproject.toml` 中的 Ruff 规则（`E`、`F`、`W`、`I`、`UP`、`B`、`DJ`，行宽 `120`）。改动模型后必须确保 `manage.py makemigrations --check --dry-run` 通过且无遗漏迁移。
- **权限与数据边界**：始终在服务端校验 `ArchiveGroup` 权限并对未授权资源返回 `404`；敏感响应与 `/api/v1/` 保持 `Cache-Control: private, no-store`；`/api/v1/` 严禁暴露回收站永久清理接口；事务加锁遵循 `ArchiveGroup` → `Folder` → `Material` → `MaterialVersion` 顺序。
- **前端与无障碍**：遵循 [`DESIGN.md`](DESIGN.md) —— 零内联 `on*=` 与 `style=` 属性（Strict CSP）、语义化 CSS Token 支持浅色/深色/高对比度模式、WCAG 2.2 AA 对比度、可键盘滚动的表格与代码块、无 JS 降级路径以及中文输入法（IME）组合输入保护。
- **Shell 脚本**：修改 `run-local.sh`、`scripts/*.sh` 或 `skills/teaminfo-library/scripts/install.sh` 后，使用 `bash -n`（POSIX 脚本另加 `sh -n`）检查语法。

## 4. 提交前验证

### 先复制源码，隔离测试输出

在仓库根目录执行。请先确认本机 16379 端口未被占用。示例需要 `rsync`。它复制工作区中 Git 已跟踪的文件，包含未提交的修改。新增文件先核对再按路径暂存。若有尚未暂存的删除，先处理删除记录再复制。请在同一个终端继续运行后续命令。

```bash
work=$(mktemp -d)
mkdir -p "$work/src" "$work/data/files" "$work/static" "$work/tmp"
git ls-files -z | rsync -a --from0 --files-from=- ./ "$work/src/"
cd "$work/src" && env -i HOME="$HOME" PATH="$OLDPWD/.venv/bin:$PATH" LANG=C.UTF-8 \
  TMPDIR="$work/tmp" SQLITE_PATH="$work/test.sqlite3" DATA_ROOT="$work/data" \
  STATIC_ROOT="$work/static" DB_ENGINE=sqlite MEILI_ENABLED=0 \
  REDIS_URL=redis://127.0.0.1:16379/0 bash --noprofile --norc
```

以下命令都在新开的隔离 Shell 内执行。先用 `pwd` 确认位于临时目录的 `src/`，并确认 `command -v python` 指向仓库虚拟环境。如需换端口请选择未占用的非零端口。端口 0 会跳过队列统计，导致相关单测无法覆盖正常路径。需要实际队列或 PostgreSQL 的集成测试请使用独立服务，配置见 [CI 工作流](.github/workflows/ci.yml)。

### 专项验证

```bash
python manage.py test library.tests.test_guide --noinput
```

浏览器测试使用 Node.js 和 Chromium。可在临时副本安装与 CI 一致的 Playwright。已具备测试环境时跳过前两行。

```bash
npm install --no-save --package-lock=false playwright@1.64.1
./node_modules/.bin/playwright install chromium
python tests/e2e/run_e2e.py --full-a11y -v tests.e2e.test_agent_dist_a11y
```

### 完整检查

```bash
ruff check .
ruff format --check .
python -m compileall -q config library tests skills
for script in run-local.sh scripts/*.sh skills/teaminfo-library/scripts/install.sh
do
  bash -n "$script" || break
done
sh -n skills/teaminfo-library/scripts/install.sh
DJANGO_DEBUG=1 python manage.py check
DJANGO_DEBUG=1 python manage.py makemigrations --check --dry-run
export DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')"
DJANGO_DEBUG=0 ENABLE_HTTPS=1 python manage.py check --deploy --fail-level WARNING
DJANGO_DEBUG=0 python manage.py collectstatic --noinput
(test ! -e .env && cp .env.example .env && docker compose --profile maintenance config -q)
coverage run --parallel-mode --concurrency=multiprocessing manage.py test library --parallel=4 --noinput
coverage combine
coverage report --fail-under=85
python tests/e2e/run_e2e.py --full-a11y -v
python tests/e2e/run_e2e.py --debug --full-a11y -v
npx --yes skills add . --list
```

检查每条命令的退出状态，有失败时先定位再继续。测试完成后用 `exit` 退出隔离 Shell，执行 `cd -` 回到仓库。保留所需的脱敏结果，再核对并清理本次 `$work` 目录。CI 还会验证镜像、服务拓扑与备份恢复。

## 5. 提交与 Pull Request 规范

- 提交信息采用 **Conventional Commits** 前缀（`feat(scope): ...`、`fix(scope): ...`、`refactor(scope): ...`、`docs: ...`、`test(scope): ...`、`ci(scope): ...`、`chore(scope): ...`）。
- 保持单次提交职责单一、可独立验证，提交 PR 时按 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) 完成核对。
- 缺陷反馈与需求建议请使用 [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/config.yml)；安全漏洞严禁在公开 Issue 中披露，请遵循 [`SECURITY.md`](SECURITY.md)。
