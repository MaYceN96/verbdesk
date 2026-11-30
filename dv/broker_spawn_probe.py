"""Diagnostic child for restricted-token process creation."""
import json,subprocess,sys,os
from pathlib import Path
out={}
for name,args in [('system',[r'C:\Windows\System32\whoami.exe','/groups']),('ad',[os.environ.get('DV_AD_EXE', str(Path(__file__).resolve().parents[1]/'vendor'/'bin'/'ad'/'agent-desktop-win32-x64.exe')),'--help']),('python',[sys.executable,'-c','print(123)'])]:
 try:
  r=subprocess.run(args,capture_output=True,timeout=10,creationflags=0x08000000)
  out[name]={'exit':r.returncode,'stdout':r.stdout.decode('utf-8',errors='replace')[:4000],'stderr':r.stderr.decode('utf-8',errors='replace')[:1000]}
 except Exception as e:out[name]={'error':repr(e),'winerror':getattr(e,'winerror',None)}
Path(sys.argv[1]).write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
