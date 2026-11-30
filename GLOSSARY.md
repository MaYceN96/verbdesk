# 名词表

> 只在这里定义一次。别处出现同义不同名，一律以本表为准。

| 名词 | 一句话 | 别用这些说法（会混淆） |
|---|---|---|
| **动词 / verb** | 对外唯一可调用的能力单位，名字在 `verbs/registry.json` 里定死 | 工具、命令、action、tool |
| **provider** | 动词的实际实现方（一个第三方驱动或我们自研） | 后端、引擎、驱动（“驱动”容易和 Windows 驱动混） |
| **ref** | 我们生成的内容锚，指向一个 UI 元素；跨快照可重定位 | 元素 ID、句柄、handle |
| **anchor** | ref 的实现细节：role + 归一化名字 + 祖先路径哈希 | —— |
| **命中 / resolve** | 用 ref 在当前 provider 里重新找到活的元素句柄 | 解析、查找（容易和 `find` 动词混） |
| **回执 / receipt** | 动作的统一返回结构：`ok` / `verified` / `checks` / `observed` / `result` / `contract_version` | 结果、response、返回值 |
| **observe** | 动作后取一次「变了什么」的轻量读取 | 校验、verify（我们的 `verify_state` 是一个动词，observe 是回执里的字段） |
| **契约 / contract** | 我们承诺不变的部分：动词表、ref 语义、错误码、回执结构 | 接口、API（太泛） |
| **靶子 / fixture** | 用来跑契约测试的固定场景（见 CONTRACTS.md） | 用例环境、测试页面 |
| **中间件 / middleware** | 插在动词与 provider 之间的横切逻辑（审批/录制/脱敏/重试） | 插件、hook |
| **路由 / routing** | 决定一个动词这次由哪个 provider 执行 | 分发、调度 |
| **折算实现** | 上游没有同名能力，用参数组合或语义近似实现（如 `clear` = `set_value("")`） | 兼容实现、降级实现 |
| **缺口** | 该动词在所有 provider 里都没有实现，需要 `own` 补 | 未实现（太笼统） |
| **STALE / stale_ref** | ref 定位不到元素了（多为元素被销毁或文本变化导致重建） | 过期、失效 |
| **ambiguous_ref** | 同一个 ref 命中多个元素，我们拒绝猜 | 冲突、重复 |
| **headed / 前台模式** | 需要真实焦点、真实光标的物理输入模式 | 有头、可见模式 |
| **existing_profile 附着** | 让页面动词接管一个**正在运行**的浏览器实例，不复制其 profile | 复用、劫持（后者有负面含义） |
| **pin / 固定版本** | 把一个 provider 的版本与校验和写死，升级需过契约测试 | 锁定 |
| **契约测试 / contract test** | 针对动词（不是针对上游工具名）写的回归测试 | 单元测试 |
| **label** | 会话句柄，用于标识和复用一个交互式会话 | session_name、tag |
| **checks** | 回执里的核实清单 `list[{kind, expected, actual, pass}]`；`verified` = `checks` 非空且全 `pass` | 校验结果、asserts |
| **result** | 回执里动词自己的产出对象（如 `launch_app` 的窗口/pid、`read_text` 的 `found`、`shell_run` 的 `exit_code`），与成败分开 | output、payload |
| **detail** | 错误对象里的保留键对象（固定键：`reason / limit / retry_after / display / source`）；契约 v0 起与旧名 `details` 双发，v1 停发 `details` | details、extras |
| **shell_session** | 持久交互式 shell 会话（与一次性 `shell_run` 区分） | pty_session、terminal |

## 一句提醒

如果一个新词表里的东西在这张表里找不到 —— **不要自己造**，先补表再用。今晚的混乱就是同一个东西有五个名字（`ref` / `ref_id` / `element_token` / `element_index` / `snapshot_id`）造成的。
