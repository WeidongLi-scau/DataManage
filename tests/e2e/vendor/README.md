# 内置无障碍检测引擎（`axe-core`）

- **软件包**：`axe-core`
- **版本**：`4.14.1`
- **许可证**：`MPL-2.0`（详见同目录 [`LICENSE`](./LICENSE) 与 [`LICENSE-3RD-PARTY.txt`](./LICENSE-3RD-PARTY.txt)）
- **来源**：npm 官方包 `axe-core@4.14.1`（Deque Systems, Inc.）
- **SHA-256（`axe.min.js`）**：`29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c`

## 使用与安全约定

- **仅限测试使用**：仅供 `tests/e2e/a11y_axe.py` 在离线自托管 Playwright WCAG 2.2 AA 端到端验证中加载（零外部 CDN 请求）。
- **严禁用于生产页面**：不得复制到 `library/static/` 或被任何 Django 模板引用。
- **不进入容器镜像**：`.dockerignore` 已排除 `tests/e2e`，生产镜像构建不会打包本目录。
