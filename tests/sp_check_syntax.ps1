$tokens = $null; $errors = $null
[System.Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'sp_clicker.ps1'), [ref]$tokens, [ref]$errors) | Out-Null
if ($errors) { $errors | ForEach-Object { $_.Message }; exit 1 } else { 'PS_OK' }
