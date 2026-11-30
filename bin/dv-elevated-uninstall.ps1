# 撤销提权 helper：结束进程并删除计划任务（删任务 = 撤销提权）
#
#   powershell -ExecutionPolicy Bypass -File bin\dv-elevated-uninstall.ps1
param(
    [string]$TaskName = "DV-ElevatedHelper"
)

$ErrorActionPreference = "Continue"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "删除计划任务需要管理员权限，正在提权..." -ForegroundColor Yellow
    Start-Process powershell -Verb RunAs -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-TaskName", "`"$TaskName`"")
    exit
}

schtasks /End /TN $TaskName 2>$null | Out-Null
schtasks /Delete /TN $TaskName /F
if ($LASTEXITCODE -eq 0) {
    Write-Host "已删除计划任务 $TaskName —— 提权已撤销（gateway 仍以普通权限运行）" -ForegroundColor Green
} else {
    Write-Warning "删除失败（exit=$LASTEXITCODE）。用 taskschd.msc 手动删 $TaskName 也一样。"
}
