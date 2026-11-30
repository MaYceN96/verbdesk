# S-p test, part 2 (Medium): from a normal (non-elevated) process, try to
# find and click the secure-desktop dialog, by UI Automation AND SendInput.
# Expect: UIA + FindWindow find NOTHING; SendInput does NOT confirm it.
# Run via the gateway shell in session 1 (NOT elevated), a few seconds after
# part 1 started the dialog. Writes
# <repo>\reports\sp-test-clicker-result.json
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

[StructLayout(LayoutKind.Sequential)]
public struct SpMouseInput { public int dx; public int dy; public uint mouseData; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }

[StructLayout(LayoutKind.Sequential)]
public struct SpKeybdInput { public ushort wVk; public ushort wScan; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }

[StructLayout(LayoutKind.Explicit)]
public struct SpInputUnion {
    [FieldOffset(0)] public SpMouseInput mi;
    [FieldOffset(0)] public SpKeybdInput ki;
}

[StructLayout(LayoutKind.Sequential)]
public struct SpInput { public uint type; public SpInputUnion u; }

public static class SpW32 {
    [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern IntPtr FindWindow(string lpClassName, string lpWindowName);
    [DllImport("user32.dll", SetLastError=true)]
    public static extern uint SendInput(uint nInputs, SpInput[] pInputs, int cbSize);
}
"@

$Title = "desktop-verbs 安全确认：keys_create"
$OutDir = Join-Path $PSScriptRoot '..\reports'; New-Item -ItemType Directory -Force -Path $OutDir | Out-Null; $Out = Join-Path $OutDir 'sp-test-clicker-result.json'
$probe = New-Object SpInput
$InputSize = [System.Runtime.InteropServices.Marshal]::SizeOf($probe)

function Find-DialogUIA {
    try {
        $root = [System.Windows.Automation.AutomationElement]::RootElement
        $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $Title)
        $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $cond)
        return ($null -ne $el)
    } catch {
        return "error: $($_.Exception.Message)"
    }
}
function Find-DialogWin32 {
    $h = [SpW32]::FindWindow($null, $Title)
    return ($h -ne [IntPtr]::Zero)
}
function Send-ClickAndEnter {
    # Mouse: move to screen center (absolute 0-65535), left down, left up.
    $move = New-Object SpInput; $move.type = 0
    $move.u.mi.dx = 32767; $move.u.mi.dy = 32767
    $move.u.mi.dwFlags = 0x8000 -bor 0x0001
    [SpW32]::SendInput(1, @($move), $InputSize) | Out-Null
    $down = New-Object SpInput; $down.type = 0
    $down.u.mi.dx = 32767; $down.u.mi.dy = 32767
    $down.u.mi.dwFlags = 0x8000 -bor 0x0002
    [SpW32]::SendInput(1, @($down), $InputSize) | Out-Null
    $up = New-Object SpInput; $up.type = 0
    $up.u.mi.dx = 32767; $up.u.mi.dy = 32767
    $up.u.mi.dwFlags = 0x8000 -bor 0x0004
    [SpW32]::SendInput(1, @($up), $InputSize) | Out-Null
    # Keys: Enter then Space (would press the default button IF reachable).
    foreach ($vk in @(0x0D, 0x20)) {
        $kd = New-Object SpInput; $kd.type = 1
        $kd.u.ki.wVk = $vk
        [SpW32]::SendInput(1, @($kd), $InputSize) | Out-Null
        $ku = New-Object SpInput; $ku.type = 1
        $ku.u.ki.wVk = $vk; $ku.u.ki.dwFlags = 0x0002
        [SpW32]::SendInput(1, @($ku), $InputSize) | Out-Null
    }
}

# Dialog should already be showing (part 1 started ~5s earlier).
$uia1 = Find-DialogUIA
$w321 = Find-DialogWin32
Send-ClickAndEnter
Start-Sleep -Seconds 2
$uia2 = Find-DialogUIA
$w322 = Find-DialogWin32
$result = @{
    uia_found_before_click = $uia1
    win32_found_before_click = $w321
    uia_found_after_click = $uia2
    win32_found_after_click = $w322
    sent_click_and_enter = $true
}
$result | ConvertTo-Json | Out-File -FilePath $Out -Encoding utf8
$result | ConvertTo-Json
