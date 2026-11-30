## 变更摘要

简要说明本次修改的内容与目的。

## 背景 / 关联 Issue

- Fixes #

## 变更类型

- [ ] 缺陷修复（`fix:`）
- [ ] 新功能（`feat:`）
- [ ] 代码重构（`refactor:`）
- [ ] 安全与可靠性加固（`fix:` / `ops:`）
- [ ] 文档更新（`docs:`）
- [ ] CI / 工程配置（`ci:` / `chore:`）

## 测试与核对清单

- [ ] `ruff check .` 与 `ruff format --check .` 通过
- [ ] `DJANGO_DEBUG=1 python manage.py check`、`ENABLE_HTTPS=1 manage.py check --deploy --fail-level WARNING` 与 `makemigrations --check --dry-run` 通过
- [ ] `python manage.py test -v 2` 全部通过（0 跳过）
- [ ] `python tests/e2e/run_e2e.py -v` 与 `--debug -v` 全部通过（含 Strict CSP 与 `axe-core` WCAG 2.2 AA，0 跳过）
- [ ] `skills/teaminfo-library/SKILL.md`（`< 500` 词）、CLI/安装器测试与 `npx skills add . --list` 通过
- [ ] 对应权威文档（`README.md`、`docs/`、`DESIGN.md`、`CHANGELOG.md`）与 `.env*.example` 已同步更新
- [ ] 已确认未暂存任何密钥、`.env`、`.env.local`、`.local-data/` 或私有测试文件
