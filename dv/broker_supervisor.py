"""ADR-003 high-integrity supervisor: broker + Medium gateway."""
from __future__ import annotations
import argparse, os, time
from pathlib import Path
from .broker_launcher import close_child, close_token, launch_gateway_as_user, prepare_inherited_channel, terminate_child
from .broker_restricted_token import restricted_medium_token
from .broker_transport import close_handle
from .elevated_broker import BrokerServer

def main() -> int:
 ap=argparse.ArgumentParser(); ap.add_argument('--python',required=True); ap.add_argument('--repo',required=True); ap.add_argument('--port',type=int,default=56202); ap.add_argument('--config',required=True); ap.add_argument('--keys',required=True); ap.add_argument('--audit',required=True); a=ap.parse_args()
 from .broker_acl import require_protected_install
 require_protected_install(str(Path(a.repo).resolve().parent), str(Path(a.audit).resolve().parent))
 br,gw,gr,bw=prepare_inherited_channel(); token=restricted_medium_token(); child=None
 try:
  child=launch_gateway_as_user(token,python_exe=a.python,cwd=a.repo,module_args=['dv.entry.http','--port',str(a.port),'--host','127.0.0.1','--config',a.config,'--keys',a.keys],read_handle=gr,write_handle=gw)
  close_handle(gr); close_handle(gw); gr=gw=None
  BrokerServer(br,bw,audit_path=a.audit).serve_forever()
  return 0
 finally:
  # Broker loss must leave ordinary gateway operations available.
  # Revocation of privileged jobs is owned by BrokerServer / Job Objects.
  close_child(child); close_token(token)
  for h in (br,gw,gr,bw): close_handle(h)
if __name__=='__main__': raise SystemExit(main())
