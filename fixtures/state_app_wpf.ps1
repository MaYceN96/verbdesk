# dv-state-fixture（WPF 版）：D 组状态型控件的靶子窗口。
#
# 为什么用 WPF 而不是 WinForms：D 组测的是 UIA 的 Toggle / SelectionItem /
# ExpandCollapse / Value 这几类 pattern。实测 WinForms 的单选框和下拉框不支持
# （ad 的 click/select 报 TIMEOUT / ACTION_NOT_SUPPORTED），WPF 全套支持。
#
# 为什么自己做靶子：拿「文件夹选项」这类系统对话框当靶子会改用户的真实设置。
#
# 跑：powershell -NoProfile -STA -File fixtures\state_app.ps1
# 标题固定 "dv-state-fixture"，适配层按标题认窗口。

Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$window = New-Object System.Windows.Window
$window.Title = "dv-state-fixture"
$window.Width = 520
$window.Height = 480
$window.WindowStartupLocation = "CenterScreen"

$grid = New-Object System.Windows.Controls.Grid
$grid.Margin = "16"

$status = New-Object System.Windows.Controls.TextBlock
$status.Text = "状态：初始"
$status.Margin = "0,0,0,8"
$status.SetValue([System.Windows.Automation.AutomationProperties]::NameProperty, "dv 状态标签")

$panel = New-Object System.Windows.Controls.StackPanel
$panel.Children.Add($status) | Out-Null

# 状态同时写进窗口标题：标题是最容易读、最不依赖 UIA 角色的观测点
function Set-Status([string]$msg) {
    $status.Text = "状态：" + $msg
    $window.Title = "dv-state-fixture | " + $msg
}

function Add-Row($control, [string]$automationName) {
    $control.Margin = "0,4,0,4"
    $control.SetValue([System.Windows.Automation.AutomationProperties]::NameProperty, $automationName)
    $panel.Children.Add($control) | Out-Null
    return $control
}

# ── 复选框（toggle / check / uncheck）
$cbA = New-Object System.Windows.Controls.CheckBox
$cbA.Content = "dv 复选框 A"
Add-Row $cbA "dv 复选框 A" | Out-Null
$cbA.Add_Checked({ Set-Status "复选框A=True" })
$cbA.Add_Unchecked({ Set-Status "复选框A=False" })

$cbB = New-Object System.Windows.Controls.CheckBox
$cbB.Content = "dv 复选框 B"
$cbB.IsChecked = $true
Add-Row $cbB "dv 复选框 B" | Out-Null

# ── 单选（SelectionItem）
$group = New-Object System.Windows.Controls.GroupBox
$group.Header = "dv 单选组"
$group.Margin = "0,4,0,4"
$group.SetValue([System.Windows.Automation.AutomationProperties]::NameProperty, "dv 单选组")
$gpanel = New-Object System.Windows.Controls.StackPanel
$group.Content = $gpanel
$panel.Children.Add($group) | Out-Null

$rb1 = New-Object System.Windows.Controls.RadioButton
$rb1.Content = "dv 单选 一"
$rb1.IsChecked = $true
$rb1.Margin = "0,2,0,2"
$rb1.SetValue([System.Windows.Automation.AutomationProperties]::NameProperty, "dv 单选 一")
$gpanel.Children.Add($rb1) | Out-Null

$rb2 = New-Object System.Windows.Controls.RadioButton
$rb2.Content = "dv 单选 二"
$rb2.Margin = "0,2,0,2"
$rb2.SetValue([System.Windows.Automation.AutomationProperties]::NameProperty, "dv 单选 二")
$gpanel.Children.Add($rb2) | Out-Null
$rb2.Add_Checked({ Set-Status "单选=二" })

# ── 下拉框（ExpandCollapse + SelectionItem）
$combo = New-Object System.Windows.Controls.ComboBox
Add-Row $combo "dv 下拉框" | Out-Null
@("选项 一", "选项 二", "选项 三") | ForEach-Object { [void]$combo.Items.Add($_) }
$combo.SelectedIndex = 0
$combo.Add_SelectionChanged({ Set-Status ("下拉=" + $combo.SelectedItem) })

# ── 树（ExpandCollapse）
$tree = New-Object System.Windows.Controls.TreeView
$tree.Height = 140
Add-Row $tree "dv 树" | Out-Null

$parent = New-Object System.Windows.Controls.TreeViewItem
$parent.Header = "dv 父节点"
$parent.IsExpanded = $false
[void]$parent.Items.Add("dv 子节点 1")
[void]$parent.Items.Add("dv 子节点 2")
[void]$tree.Items.Add($parent)

$other = New-Object System.Windows.Controls.TreeViewItem
$other.Header = "dv 另一个父节点"
[void]$other.Items.Add("dv 子节点 3")
[void]$tree.Items.Add($other)

$tree.Add_SelectedItemChanged({ Set-Status ("树选中=" + $tree.SelectedItem.Header) })

# ── 文本框（Value）
$text = New-Object System.Windows.Controls.TextBox
Add-Row $text "dv 文本框" | Out-Null
$text.Add_TextChanged({ Set-Status ("文本长度=" + $text.Text.Length) })

$grid.Children.Add($panel) | Out-Null
$window.Content = $grid

$app = New-Object System.Windows.Application
$app.Run($window) | Out-Null
