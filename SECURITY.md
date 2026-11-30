# 安全说明

- 网关只监听 `127.0.0.1`，提权 broker 只接受本机网关的请求。请勿把任一端口直接暴露到公网；远程访问请走你自己控制的加密隧道。
- 每个 caller 用独立 key，权限按组授予（如 `gui`、`shell`、`shell:elevated`）。只给需要的组，用不到的 key 及时 `keys_revoke`。
- `shell:elevated` 能以管理员身份执行命令，等同于把这台电脑交给持 key 的一方，请谨慎授予。
- 发现安全问题请通过 GitHub 私密漏洞报告（Security → Report a vulnerability）联系，不要在公开 issue 里贴细节。
