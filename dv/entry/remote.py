"""MCP transport adapter; execution and identity belong to the gateway."""
from ..client import Client, ClientError
from ..gateway_keys import MANAGEMENT_VERBS, MANAGEMENT_WRITE_VERBS, synthesize_client_timeout_receipt
from ..registry import load_registry

class RemoteApp:
    def __init__(self, url, key, *, allow_http=False, timeout: float = 170):
        self.timeout = timeout
        self.client = Client(url,key,allow_http=allow_http,timeout=timeout)
        self.registry = load_registry()

    def call(self, verb, **args):
        if verb not in MANAGEMENT_VERBS:
            args = {k:v for k,v in args.items() if k != 'caller' and not k.startswith('_')}
        else:
            args = {k:v for k,v in args.items() if not k.startswith('_')}
            if verb in MANAGEMENT_WRITE_VERBS and 'caller_timeout_s' not in args:
                args['caller_timeout_s'] = int(self.timeout)
        return self.request('/call',{'verb':verb,'args':args}, verb=verb)

    def request(self,path,payload=None, *, verb: str = ''):
        try:
            return self.client._request(path,payload)
        except ClientError as exc:
            msg = str(exc).lower()
            if verb in MANAGEMENT_WRITE_VERBS and (exc.status == 408 or 'timeout' in msg or 'timed out' in msg):
                return synthesize_client_timeout_receipt(verb, self.timeout)
            return {'ok':False,'error':{'code':'gateway_error','message':str(exc),'status':exc.status}}
