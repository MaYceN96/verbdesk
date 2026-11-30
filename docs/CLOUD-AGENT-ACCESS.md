# 云 agent 接入

调用方在自己的云电脑运行客户端；Windows gateway执行桌面/shell。每个agent使用独立caller/key。推荐通过SSH隧道在云电脑提供本地127.0.0.1:56202；远程直连使用HTTPS。此处不开放公网端口。

## 录入

将项目中的dv、verbs、tools/agent_access.py放在同一目录结构（stdlib，无pip依赖），运行：

```bash
python3 tools/agent_access.py configure --url http://127.0.0.1:56202
python3 tools/agent_access.py check
python3 tools/agent_access.py call snapshot --args '{"provider":"ad","compact":true}'
python3 tools/agent_access.py submit snapshot --args '{"provider":"ad"}'
python3 tools/agent_access.py requests
python3 tools/agent_access.py status REQUEST_ID
python3 tools/agent_access.py cancel REQUEST_ID
```

configure隐藏输入API key；不能在命令行传key。默认配置：Linux ~/.config/desktop-verbs/agent.json（支持XDG_CONFIG_HOME）；Windows %LOCALAPPDATA%/desktop-verbs/agent.json。可用--config指定。POSIX0600，Windows当前用户专用ACL。不得把文件提交Git或放报告。

## MCP

配置MCP stdio命令为`python3 -m dv.entry.mcp`，工作目录设为项目根；可用DV_AGENT_CONFIG指定已录入配置。MCP只转发到HTTP，API key决定身份。兼容relay也要求同一配置，旧caller前言不再接受。

## 请求语义

同步/call与/chain回执附request_id。POST /requests {verb,args}返回202，GET /requests/{id}查询，POST /requests/{id}/cancel取消；只可访问本人记录。异步chain用verb=chain,args={steps,cleanup,stop_on_error}。

queued取消阻止执行；running取消只标记cancellation_requested，单次provider调用需等实际返回，chain步骤间响应取消并执行cleanup。shell_start返回的job仍通过shell_status/shell_kill管理；请求完成不表示后台job完成。状态保留最多256条、完成后300秒，服务重启清空，不承诺持久恢复。GET /runtime查看队列及本人请求统计。caller状态空闲30分钟且无活跃调用后回收，旧ref需重新获取。

## 服务端签发

管理员在Windows私有终端使用：

```text
python bin/dv-keys.py --keys C:/ProgramData/desktop-verbs/api-keys.json create --caller cloud-agent --scopes gui,shell
python bin/dv-keys.py --keys C:/ProgramData/desktop-verbs/api-keys.json list
python bin/dv-keys.py --keys C:/ProgramData/desktop-verbs/api-keys.json revoke --caller cloud-agent
```

create 输出明文仅用于私下交付。默认不给 shell:elevated，需要提权时由主人逐把签发。真实远程提权调用需在隧道恢复后再验收。
