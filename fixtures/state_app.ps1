# dv-state-fixture：D 组（状态型控件）的靶子窗口。
#
# 为什么自己做靶子：D 组要测 toggle / check / uncheck / select / expand / collapse，
# 拿「文件夹选项」或「查看→显示」这类系统对话框当靶子会改用户的真实设置。
# 这个窗口是我们自己的，怎么点都不影响系统。
#
# 跑：powershell -NoProfile -STA -File fixtures\state_app.ps1
# 窗口标题固定 "dv-state-fixture"，适配层按标题认窗口。

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = "dv-state-fixture"
$form.Size = New-Object System.Drawing.Size(520, 480)
$form.StartPosition = "CenterScreen"

$status = New-Object System.Windows.Forms.Label
$status.Text = "状态：初始"
$status.SetBounds(16, 12, 470, 24)
$status.Name = "dv 状态标签"
$form.Controls.Add($status)

function Update-Status([string]$msg) { $status.Text = "状态：" + $msg }

# ── 复选框（toggle / check / uncheck）
$cbA = New-Object System.Windows.Forms.CheckBox
$cbA.Text = "dv 复选框 A"
$cbA.SetBounds(16, 48, 200, 26)
$cbA.Add_CheckedChanged({ Update-Status ("复选框A=" + $cbA.Checked) })
$form.Controls.Add($cbA)

$cbB = New-Object System.Windows.Forms.CheckBox
$cbB.Text = "dv 复选框 B"
$cbB.Checked = $true
$cbB.SetBounds(16, 78, 200, 26)
$cbB.Add_CheckedChanged({ Update-Status ("复选框B=" + $cbB.Checked) })
$form.Controls.Add($cbB)

# ── 单选（同一组内互斥）
$rb1 = New-Object System.Windows.Forms.RadioButton
$rb1.Text = "dv 单选 一"
$rb1.Checked = $true
$rb1.SetBounds(16, 110, 120, 26)
$rb1.Add_CheckedChanged({ if ($rb1.Checked) { Update-Status "单选=一" } })
$form.Controls.Add($rb1)

$rb2 = New-Object System.Windows.Forms.RadioButton
$rb2.Text = "dv 单选 二"
$rb2.SetBounds(150, 110, 120, 26)
$rb2.Add_CheckedChanged({ if ($rb2.Checked) { Update-Status "单选=二" } })
$form.Controls.Add($rb2)

# ── 下拉框（select）
$combo = New-Object System.Windows.Forms.ComboBox
$combo.SetBounds(16, 146, 220, 26)
$combo.DropDownStyle = [System.Windows.Forms.ComboBoxStyle]::DropDownList
$combo.Name = "dv 下拉框"
$combo.AccessibleName = "dv 下拉框"
@("选项 一", "选项 二", "选项 三") | ForEach-Object { [void]$combo.Items.Add($_) }
$combo.SelectedIndex = 0
$combo.Add_SelectedIndexChanged({ Update-Status ("下拉=" + $combo.SelectedItem) })
$form.Controls.Add($combo)

# ── 树（expand / collapse）
$tree = New-Object System.Windows.Forms.TreeView
$tree.SetBounds(16, 186, 240, 160)
$tree.Name = "dv 树"
$tree.AccessibleName = "dv 树"
$parent = $tree.Nodes.Add("dv 父节点")
[void]$parent.Nodes.Add("dv 子节点 1")
[void]$parent.Nodes.Add("dv 子节点 2")
$other = $tree.Nodes.Add("dv 另一个父节点")
[void]$other.Nodes.Add("dv 子节点 3")
$tree.Add_AfterExpand({ Update-Status ("展开=" + $tree.SelectedNode.Text) })
$tree.Add_AfterCollapse({ Update-Status ("收起=" + $tree.SelectedNode.Text) })
$form.Controls.Add($tree)

# ── 文本框（set_value / clear 的第二个靶子）
$text = New-Object System.Windows.Forms.TextBox
$text.SetBounds(272, 186, 220, 26)
$text.Name = "dv 文本框"
$text.AccessibleName = "dv 文本框"
$text.Text = ""
$text.Add_TextChanged({ Update-Status ("文本长度=" + $text.Text.Length) })
$form.Controls.Add($text)

[void]$form.Show()
[System.Windows.Forms.Application]::Run($form)
