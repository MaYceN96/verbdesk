param(
 [ValidateSet('Show','History','Expand','Cleanup')][string]$Mode='Show',
 [Parameter(Mandatory=$true)][string]$AppId,
 [string]$Tag='dvtest',
 [string]$Title='DV owned notification',
 [string]$Name='DV Notification Acceptance'
)
# Disposable, owned identities only; never registers as another application's AUMID.
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
if ($AppId -notmatch '^DV\.Acceptance\.[a-f0-9]{12}$') { throw 'Not an owned fixture identity' }
[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] | Out-Null
$key='HKCU:\Software\Classes\AppUserModelId\'+$AppId
if ($Mode -eq 'Expand') {
 if (!(Test-Path $key) -or (Get-ItemProperty -LiteralPath $key).DisplayName -ne $Name) { throw 'Unknown fixture registration' }
 Add-Type -AssemblyName UIAutomationClient
 Add-Type -AssemblyName UIAutomationTypes
 Add-Type 'using System;using System.Runtime.InteropServices;public class DvFixtureForeground{[DllImport("user32.dll")]public static extern IntPtr GetForegroundWindow();}'
 $root=[System.Windows.Automation.AutomationElement]::FromHandle([DvFixtureForeground]::GetForegroundWindow())
 $byTitle=New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty,'Title')
 $titles=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$byTitle)
 $matches=@()
 foreach ($text in $titles) {
  if ($text.Current.Name -ne $Title) { continue }
  $node=$text
  for ($i=0;$i -lt 12 -and $null -ne $node;$i++) {
   if ($node.Current.ControlType -eq [System.Windows.Automation.ControlType]::ListItem) { $matches+=,$node;break }
   $node=[System.Windows.Automation.TreeWalker]::ControlViewWalker.GetParent($node)
  }
 }
 if ($matches.Count -ne 1) { throw 'Owned notification row is not unique' }
 $pattern=$matches[0].GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
 $pattern.Expand()
 Start-Sleep -Milliseconds 300
 @{expanded=$true;title=$Title} | ConvertTo-Json -Compress
 exit
}
if ($Mode -eq 'Cleanup') {
 [Windows.UI.Notifications.ToastNotificationManager]::History.Clear($AppId)
 if (Test-Path $key) { Remove-Item -LiteralPath $key -Recurse }
 $remaining=@([Windows.UI.Notifications.ToastNotificationManager]::History.GetHistory($AppId))
 @{cleaned=$true;registration_removed=(!(Test-Path $key));history_count=$remaining.Count} | ConvertTo-Json -Compress
 exit
}
if ($Mode -eq 'Show') {
 if (!(Test-Path $key)) {
  New-Item -Path $key | Out-Null
  New-ItemProperty -Path $key -Name DisplayName -Value $Name -PropertyType String | Out-Null
  New-ItemProperty -Path $key -Name ShowInSettings -Value 0 -PropertyType DWord | Out-Null
 } elseif ((Get-ItemProperty -LiteralPath $key).DisplayName -ne $Name) { throw 'Fixture registration identity mismatch' }
 $xml=New-Object Windows.Data.Xml.Dom.XmlDocument
 $safe=[System.Security.SecurityElement]::Escape($Title)
 $xml.LoadXml("<toast scenario='reminder'><visual><binding template='ToastGeneric'><text>$safe</text><text>Owned disposable acceptance fixture</text></binding></visual><actions><action activationType='system' arguments='dismiss' content='DV Confirm'/></actions></toast>")
 $toast=New-Object Windows.UI.Notifications.ToastNotification $xml
 $toast.Tag=$Tag
 $toast.Group='dv-owned'
 $toast.ExpirationTime=[DateTimeOffset]::Now.AddMinutes(15)
 $notifier=[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId)
 $notifier.Show($toast)
 Start-Sleep -Milliseconds 500
}
$items=@([Windows.UI.Notifications.ToastNotificationManager]::History.GetHistory($AppId) | ForEach-Object { @{tag=$_.Tag;group=$_.Group} })
@{history=$items;count=$items.Count;appid=$AppId} | ConvertTo-Json -Compress -Depth 5
