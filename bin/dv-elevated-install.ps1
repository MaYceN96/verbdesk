# 安装提权 helper：创建「登录时以最高权限运行」的计划任务（一次 UAC，之后永久免弹窗）
#
#   powershell -ExecutionPolicy Bypass -File bin\dv-elevated-install.ps1
#   powershell -ExecutionPolicy Bypass -File bin\dv-elevated-install.ps1 -Repo "C:\path\to\verbdesk" -TaskName "DV-ElevatedHelper"
#
# 撤销：bin\dv-elevated-uninstall.ps1（删任务即撤销提权）
param(
    [string]$Repo = (Split-Path -Parent (Split-Path -Parent $PSCommandPath)),
    [string]$TaskName = "DV-ElevatedHelper",
    [string]$Pythonw = ""
)

$ErrorActionPreference = "Stop"

# ---- 自提权：只有注册计划任务这一步需要管理员 ----
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "需要管理员权限注册计划任务，正在提权（会弹一次 UAC）..." -ForegroundColor Yellow
    $args = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"",
              "-Repo", "`"$Repo`"", "-TaskName", "`"$TaskName`"")
    if ($Pythonw) { $args += @("-Pythonw", "`"$Pythonw`"") }
    Start-Process powershell -Verb RunAs -ArgumentList $args
    exit
}

# ---- 找 pythonw.exe ----
if (-not $Pythonw) {
    $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if (-not $py) { throw "找不到 python.exe，请用 -Pythonw 显式指定 pythonw.exe 路径" }
    $Pythonw = $py -replace 'python\.exe$', 'pythonw.exe'
}
if (-not (Test-Path $Pythonw)) { throw "找不到 pythonw.exe：$Pythonw" }
if (-not (Test-Path (Join-Path $Repo "dv\entry\elevated_helper.py"))) {
    throw "仓库路径不对：$Repo（缺少 dv\entry\elevated_helper.py）"
}

Write-Host "repo     : $Repo"
Write-Host "pythonw  : $Pythonw"
Write-Host "task     : $TaskName"

# ---- 注册任务：登录时触发，最高权限，无控制台窗口 ----
# 注意：schtasks 的 /TR 有 262 字符上限，所以只放必要的 cd + 模块启动，路径参数走默认值。
$tr = "cmd.exe /c cd /d `"$Repo`" && `"$Pythonw`" -m dv.entry.elevated_helper"
if ($tr.Length -gt 260) { throw "命令行太长（$($tr.Length) 字符），请把仓库放到更短的路径" }

schtasks /Create /TN $TaskName /TR $tr /SC ONLOGON /RL HIGHEST /F | Out-Host
if ($LASTEXITCODE -ne 0) { throw "schtasks 创建失败（exit=$LASTEXITCODE）" }

# ---- 立刻起一次，不用等下次登录 ----
schtasks /Run /TN $TaskName | Out-Host
Start-Sleep -Seconds 2

# ---- 验证：走 pipe ping，确认 helper 真在线且 token 是提权的 ----
$ping = Join-Path $Repo "bin\dv-elevated-ping.py"
if (Test-Path $ping) {
    & python $ping
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "helper 没回应。查 .state\elevated-helper.log，或在任务计划程序里看 $TaskName 的历史记录。"
    }
}

Write-Host ""
Write-Host "完成。撤销：powershell -ExecutionPolicy Bypass -File bin\dv-elevated-uninstall.ps1" -ForegroundColor Green
