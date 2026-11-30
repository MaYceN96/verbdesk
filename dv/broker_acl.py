"""Fail-closed protected broker installation ACL inspection (Windows)."""
from pathlib import Path
import json
import subprocess

SCRIPT = r'''
param([string]$CodeRoot,[string]$DataRoot)
$ErrorActionPreference='Stop'
$bad=New-Object System.Collections.Generic.List[object]
$count=0
$trusted=@('S-1-5-18','S-1-5-32-544')
foreach($root in @($CodeRoot,$DataRoot)) {
 $items=@(Get-Item -LiteralPath $root -Force)+@(Get-ChildItem -LiteralPath $root -Recurse -Force)
 foreach($item in $items) {
  $count++
  if(($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){$bad.Add(@{path=$item.FullName;reason='reparse_point'});continue}
  $acl=Get-Acl -LiteralPath $item.FullName
  $owner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
  if($owner -notin $trusted){$bad.Add(@{path=$item.FullName;reason='untrusted_owner';sid=$owner})}
  foreach($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
   # Reject all mutating rights for every principal except SYSTEM/Administrators.
   $mask=[int64]$rule.FileSystemRights
   if($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $trusted -and ($mask -band 0x000D0156) -ne 0){$bad.Add(@{path=$item.FullName;reason='untrusted_write';sid=$rule.IdentityReference.Value;rights=$mask})}
  }
 }
 $acl=Get-Acl -LiteralPath $root
 if(-not $acl.AreAccessRulesProtected){$bad.Add(@{path=$root;reason='root_inheritance_enabled'})}
}
@{ok=($bad.Count -eq 0);inspected=$count;violations=@($bad.ToArray())}|ConvertTo-Json -Depth 5 -Compress
'''

def inspect_install(code_root: str, data_root: str) -> dict:
    # ScriptBlock parameters avoid interpolating path text into executable code.
    import base64
    code = '& {\n' + SCRIPT + '\n} ' + "'" + str(Path(code_root)).replace("'", "''") + "' '" + str(Path(data_root)).replace("'", "''") + "'"
    encoded = base64.b64encode(code.encode('utf-16le')).decode('ascii')
    result = subprocess.run([r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError('ACL inspection failed: ' + result.stderr.decode('utf-8', errors='replace'))
    report = json.loads(result.stdout.decode('utf-8-sig'))
    return report

def require_protected_install(code_root: str, data_root: str) -> dict:
    report = inspect_install(code_root, data_root)
    if not report['ok']:
        raise RuntimeError('Unsafe broker installation ACL: ' + json.dumps(report))
    return report
