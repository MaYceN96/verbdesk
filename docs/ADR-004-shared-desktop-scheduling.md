# ADR-004: 共享桌面调度与多 caller 状态隔离

> 状态：保守桌面调度版本已实现并安装生产，验证通过

## 决策

- App入口共用可重入桌面队列。进程内FIFO、有界64个等待者、默认等待30秒；跨进程使用同用户LOCALAPPDATA下OS文件锁，进程死亡自动释放。跨进程不承诺FIFO。
- 当前桌面provider存在共享快照/焦点状态，默认全部桌面读写保守排队；provider元数据及gateway shell独立并发。后续有证据证明独立的DOM会话可进一步细分，不能直接放开共享daemon快照。
- /chain整段持有租约，步骤及失败cleanup执行后释放；调用者断线时排队项取消，运行中调用等待上游实际结束后才释放，防止后台动作与下一租约交错。
- HTTP caller来自API key；caller拥有独立App引用、窗口缓存、记录和cua实例。session使用caller hash命名空间，不能靠args.session跨caller。
- 本机relay仍是受信本机兼容入口，caller前言不是认证；不能把其本机标签隔离宣称为安全认证。HTTP为多profile认证共享入口。
- 按需双击启停，无新增开机或登录自启。未授权Git提交。

## 实现与验收

新增dv/scheduler.py、tests/test_scheduler.py、tests/test_http_isolation.py；修改dv/app.py、dv/chain.py、dv/auth.py、dv/events.py、dv/entry/{http,mcp}.py。

- 最终全套145项、0失败、0错误；覆盖跨进程锁/进程死亡释放、FIFO、容量/取消、chain不交错、MCP等待超时不执行、caller ref/cache/记录隔离、HTTP双caller、撤销最后key/删除文件fail-closed、事件live/replay隔离、桌面占用时shell推进及幂等键冲突。
- 临时56204真实provider验收5/5（健康、双caller快照、cua元数据、未知作用域ref拒绝、双caller shell）；测试服务已结束、临时key文件删除。
- 受保护安装更新成功；最终生产本机/VPS各6/6，普通shell仍Medium。报告在reports/adr003/production/adr004-{tests,live,deployment,production}.json。
- HTTP幂等键不同payload拒409；相同key正在执行返回409 pending，不重复执行。身份/权限检查先于缓存；SSE每次发帧前重验key；无owner私有事件不广播。
- caller显式session_start/end在共享服务拒绝，防止终止共享provider生命周期；使用caller-local session。跨caller未知ref不自动刷新重试。

## 已知边界

- 这是资源安全优先的保守版本；桌面provider读取也排队，尚不支持不同tab独立并发。shell和元数据可并发。
- 队列FIFO限定单进程；跨进程只保证互斥。没有跨进程全局公平队列；本机relay仍未认证，不能用自报profile标签代替key。
- 等待中的HTTP断线/MCP超时取消；已执行上游调用不能强制撤销，保持租约直到上游返回。独立MCP输入EOF的主动取消尚未接入，进程死亡释放OS锁。
- OS锁路径按Windows用户共享；跨Windows账户不在本轮范围。不把共享桌面可见内容当作信息保密边界。
- Git可执行文件返回Permission denied，未运行git diff --check、未提交/推送；Python测试和语法检查通过。
