# 第三方组件与许可

本项目自身以 **Apache-2.0** 发布（见 [LICENSE](LICENSE)）。

我们不修改、不内嵌任何第三方源码，只通过它们公开的 CLI / MCP 接口调用；二进制不进 git，由 `tools/fetch_vendor.py` 从官方源拉取并校验 SHA256。

---

## 1. agent-desktop

| 项 | 内容 |
|---|---|
| 项目 | `vercel-labs/agent-desktop`（npm: `agent-desktop`） |
| 固定版本 | 1.2.0 |
| 许可 | **Apache-2.0** |
| 我们的使用方式 | 调用其 CLI / `mcp` 子命令；未修改源码 |
| 义务 | 保留许可与版权声明；如将来修改则需标注修改的文件 |
| 许可全文 | https://www.apache.org/licenses/LICENSE-2.0 （与本仓库 [LICENSE](LICENSE) 同一份文本） |

## 2. Tesseract OCR（可选依赖）

| 项 | 内容 |
|---|---|
| 项目 | `tesseract-ocr/tesseract` |
| 本机版本 | 5.5.0.20241111（`C:/Program Files/Tesseract-OCR/tesseract.exe`） |
| 许可 | **Apache-2.0** |
| 我们的使用方式 | 以子进程调用 `tesseract <png> stdout -l <lang> --psm <n>`；未修改、未内嵌、不打包 |
| 何时需要 | 只有 `read_text` 动词与 `verify_failed` 的 OCR 自查会用到（没有无障碍树的目标） |
| 义务 | 不打包二进制 → 不承担再分发义务；文档中声明依赖与版本即可（见 [DEPENDENCIES.md](DEPENDENCIES.md)） |
| 许可全文 | https://www.apache.org/licenses/LICENSE-2.0 |

## 3. cua-driver

| 项 | 内容 |
|---|---|
| 项目 | `trycua/cua`（发布标签 `cua-driver-rs-v*`；npm `@trycua/cua-driver-*`） |
| 固定版本 | 0.46.1 |
| 许可 | **MIT AND MPL-2.0** |
| 我们的使用方式 | 调用 daemon（命名管道）与 CLI（`list-tools` / `describe` / `call`）；未修改源码 |
| 义务 | MIT 部分：保留版权与许可声明 |

### MIT 许可文本（cua-driver）

```
MIT License

Copyright (c) trycua and contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### MPL-2.0 部分：`cua_driver_node_runtime.node`

该文件（随 npm 包 `@trycua/cua-driver-*` 分发）是兼容编译产物，派生自
`uniffi-bindgen-react-native` 0.31.0-3，按其 `node-runtime-NOTICE.md` 声明以 **MPL-2.0** 授权。

- 我们**不修改**该文件，因此不触发 MPL 的源码公开义务。
- 若将来必须修改：改动必须按 MPL-2.0 公开该文件的对应源码，并在 [PATCHES.md](PATCHES.md) 登记。
- 上游对应源码获取方式：pinned npm 开发依赖 + 上游 `scripts/build-node-runtime.mjs` 的确定性变换。
- MPL-2.0 全文：https://www.mozilla.org/en-US/MPL/2.0/

---

## 3. 我们不分发的东西

| 项 | 原因 |
|---|---|
| provider 二进制（约 100MB） | 体积 + 版本校验；由官方源拉取，用户拿到的是上游签名版本 |
| 任何浏览器 profile / cookie 数据 | 安全与许可双重原因 |
| 上游源码副本 | 仅在需要打补丁时按 PATCHES.md 的登记提供最小上下文，不整包复制 |

## 4. 检查清单（发版前）

- [ ] `LICENSE` 存在且为 Apache-2.0 全文
- [ ] 本文档列出的版本号与 `vendor/manifest.json` 一致
- [ ] 未修改任何 provider 源码；若有，`PATCHES.md` 已登记且 MPL 文件未被触碰
- [ ] 仓库内不含二进制（`vendor/bin/` 已被 `.gitignore` 排除）
