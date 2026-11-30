# 靶子（fixtures）

契约测试用的固定场景。三个，不多不少。

## F1 — 资源管理器（本地，无副作用）

| 项 | 内容 |
|---|---|
| 打开什么 | `<repo>\fixtures` |
| 测什么 | 树结构读取、图标类无名元素、窗口几何、键盘多选、拖拽 |
| 准备 | 本目录下的 `rename-me.txt`、`drag-me.txt` 等哑文件（可重建） |
| 副作用 | 允许在本目录内改名/移动；测完由 `tests/conftest.py` 复原 |

## F2 — Edge 普通页（不需要登录）

| 项 | 内容 |
|---|---|
| 打开什么 | `https://example.com`，或本目录下 `local-page.html`（更稳） |
| 测什么 | 页面读取、地址栏输入、tab 操作、`beforeunload` 对话框、下载 |
| 准备 | 无登录态要求 |
| 副作用 | 无 |

## F4 状态控件靶子（D 组）

| 文件 | 说明 |
|---|---|
| `state_app_wpf.ps1` | **主靶子**。WPF，标题 `dv-state-fixture`，含复选框/单选组/下拉框/树/文本框；状态同时写进窗口标题，便于不依赖 UIA 角色做观测 |
| `state_app.ps1` | WinForms 版，留作对照：单选与下拉不支持 UIA pattern，ad 会超时 |

另有 `clip-target.png`（32×32，纯脚本生成）：F05 图片剪贴板的靶子。

跑法：`powershell -NoProfile -STA -File fixtures\state_app_wpf.ps1`（PS 5.1 需要 UTF-8 BOM）

## F3 — Edge 抖音页（真实密集页）

| 项 | 内容 |
|---|---|
| 打开什么 | 抖音搜索页 + 视频详情页 |
| 测什么 | 无名图标（铅笔、评论区按钮）、`role=option`、自动播放导致节点重建、评论区展开 |
| 准备 | **使用者自己登录**；测试不登录、不保存凭证 |
| 副作用 | **只读为主**。任何写操作（`page_upload`、发布、点赞）默认跳过，需显式 `--allow-write` 并人工确认 |

## 重建 F1 的哑文件

```bash
python fixtures/make_fixtures.py
```

会生成固定内容的文本文件（内容里带哈希，便于验证拖拽/改名结果）。
