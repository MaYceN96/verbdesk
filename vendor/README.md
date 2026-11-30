# vendor

provider 二进制的**基线与校验**放在这里；二进制本体不进 git。

## 为什么不进 git

| 原因 | 数字 |
|---|---|
| 体积 | cua-driver 全家 ≈ 95MB，agent-desktop ≈ 3.7MB |
| 合规 | 从官方源拉取 = 用户拿到上游签名版本，我们不做再分发 |
| 可审计 | `manifest.json` 里版本 + SHA256 就是基线，改基线是一个可 review 的 diff |

## 用法

```bash
python tools/fetch_vendor.py            # 拉缺的、校验全部
python tools/fetch_vendor.py --verify   # 只校验（CI 用）
python tools/fetch_vendor.py --manifest # 从本地文件回填 SHA256（维护用，慎用）
```

## 升 / 降级流程

1. 改 `manifest.json` 里的 `version` 与 `source.url`
2. `python tools/fetch_vendor.py`（会因 hash 不匹配而失败，这是预期的）
3. `python tools/fetch_vendor.py --manifest` 回填新 hash
4. 跑 `CONTRACTS.md` 的 J07（升级不改变行为）
5. `PATCHES.md` 若涉及补丁，确认补丁在新版仍能应用

## 目录

```
vendor/
  manifest.json      ← 基线（进 git）
  bin/               ← 二进制（.gitignore 排除）
    ad/agent-desktop-win32-x64.exe
    cua/cua-driver.exe 等
```

## 许可

各文件的许可与义务见 [../THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。
特别注意 `cua_driver_node_runtime.node` 是 **MPL-2.0**，不得修改。
