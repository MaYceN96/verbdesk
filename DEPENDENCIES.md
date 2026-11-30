# 本机依赖（外部工具清单）

这份文件回答一个问题：**跑起来需要本机装什么**。开源发布时按这份清单说明——我们不打包这些工具，
只通过它们的公开 CLI 调用；缺了会**明确报错**，不会静默降级。

约定：**任何外部工具都必须能覆盖路径**（环境变量优先），因为不同机器的安装位置不一样。

---

## 1. 必需

| 工具 | 本机版本 / 路径 | 用途 | 覆盖方式 | 缺了会怎样 |
|---|---|---|---|---|
| Python | 3.11+（本机 3.11 / 3.14 都在用） | 适配层本体 | — | 起不来 |
| agent-desktop | 1.2.0，`vendor/bin/ad/agent-desktop-win32-x64.exe` | `ad` provider：UIA 快照、语义动作、窗口列表、**截图** | `config.json` 的 `providers.ad.exe` | `ad` 不可用 → 路由退到 `cua`，全无则 `provider_unavailable` |
| cua-driver | 0.46.1，`vendor/bin/cua/cua-driver.exe` | `cua` provider：页面通道、`delivery_mode:foreground` 物理输入 | `config.json` 的 `providers.cua.exe` + `socket` | 同上 |

两者的许可、固定版本与 SHA256 见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 `vendor/manifest.json`。
二进制不进 git，`tools/fetch_vendor.py` 拉取并校验。

## 2. 可选（用到才需要）

| 工具 | 本机版本 / 路径 | 谁会用 | 覆盖方式 | 缺了会怎样 |
|---|---|---|---|---|
| **Tesseract OCR** | 5.5.0.20241111，`C:\Program Files\Tesseract-OCR\tesseract.exe` | `read_text` 动词（截图 → 文本）；`verify_failed` 的送达自查 | `DV_TESSERACT` 环境变量 → `PATH` → 常见安装路径 | `read_text` 回 `provider_unavailable`（写明装了哪个路径），**不返回空文本** |
| Tesseract 语言包 | `tessdata/`：`eng`、`chi_sim`、`chi_tra`、`osd` | 中文界面 OCR | `TESSDATA_PREFIX` 环境变量；否则用 exe 同级 `tessdata` | 指定语言不存在时 tesseract 自己报错，我们原样带出 |
| Pillow | 已装（Hermes venv） | `read_text(region=[x,y,w,h])` 裁剪 | — | 不传 `region` 就不需要；传了会报 `region 裁剪需要 Pillow` |

为什么 OCR 是"可选"：只有**没有无障碍树**的目标才需要它（Qt 的微信、部分 Electron/自绘界面）。
记事本 / WPF / 大多数原生应用走 UIA，根本不用截图。

## 2b. 不需要外部工具、但要知道的本地副作用

| 能力 | 实现 | 副作用 |
|---|---|---|
| `paste_text` 的 `click_at` | `dv/input_win.py`（ctypes `SetCursorPos` + `mouse_event`） | **会移动用户的鼠标并在该点左键单击**；只在调用方显式给坐标时执行 |
| `paste_text` 的粘贴 | cua `press_key ctrl+v` + `delivery_mode:foreground` | **会覆盖系统剪贴板**（当前实现不保存原内容）；会短暂切换前台并恢复 |

## 3. OCR 的能力边界（别把它的结论当精确相等）

| 场景 | 可信度 |
|---|---|
| 白底黑字、字号正常（原生 EDIT、对话框、记事本） | 可靠；实测 95ms 读出 `ocrprobe4681` |
| 深色主题 + 小字号（WPF 深色窗口） | **不可靠**：实测把自己刚写进去的 `ocrprobe4681` 读成 `dvQR` |
| 中文小字（微信气泡里的技术日志） | 部分可用，会掉字；只适合"包含/改动前后差异"这类宽松断言 |

所以 `read_text` 只提供 `text` + 可选的 `found`（不区分大小写的包含判定），
**不提供**"文本完全相等"这种断言。要精确判定就用 UIA 的 `get`。

## 4. 本机还装了但本项目不依赖的东西（写在这里免得以后误判）

| 工具 | 为什么记一笔 |
|---|---|
| Windows 11 自带的 `PowerShell 5.1` | 只有 `fixtures/` 的靶子脚本用它起窗口 |
| git-bash（MSYS） | 开发时敲命令用；代码里不调 shell |
| Hermes 自带 Python（3.14.9） | 我的执行环境；`dv` 本身不挑发行版 |

## 5. 换机器时的最小检查

```bash
python -c "import dv; print('ok')"                  # 本体
python tools/dv.py health                            # ad / cua 是否可用
python tools/dv.py call read_text '{"window_id":"<id>","contains":"x"}'
```

`health` 里 `ad` / `cua` 任一不可用都会写明原因（版本不符、daemon 没起、路径错），
不要把"环境没配好"当成"动词不支持"——错误码是 `provider_unavailable`，不是 `unsupported_action`。
