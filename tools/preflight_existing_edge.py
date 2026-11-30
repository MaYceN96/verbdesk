"""Read-only audit for existing Edge browser-attachment candidates."""
from __future__ import annotations
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dv.client import load_config
from dv.entry.remote import RemoteApp


def main() -> int:
    report = {'completed': False, 'scope': 'read-only current windows and existing-profile attachment preflight'}
    cfg = load_config()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    key = cfg['api_key']

    def get(path):
        req = urllib.request.Request('http://127.0.0.1:56202' + path,
                                     headers={'X-API-Key': key, 'Content-Type': 'application/json'})
        try:
            with opener.open(req, timeout=20) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    status, identity = get('/identity')
    report['authenticated_identity'] = {'http_status': status, 'authenticated': identity.get('authenticated'),
                                        'caller': identity.get('caller'), 'scopes': identity.get('scopes')}
    app = RemoteApp(cfg['url'], key, allow_http=bool(cfg.get('allow_http', False)))
    windows = app.call('list_windows', provider='cua')
    report['windows_summary'] = {'ok': windows.get('ok') is True}
    data = windows.get('observed', {}).get('data', {})
    candidates = []
    for key_name in ('value', 'windows', '_legacy_windows'):
        container = data.get(key_name) if isinstance(data, dict) else None
        if isinstance(container, dict):
            candidates.extend(container.get('sample', []))
        elif isinstance(container, list):
            candidates.extend(container)
    unique = {}
    for row in candidates:
        if isinstance(row, dict):
            unique[int(row['window_id'])] = row
    rows = list(unique.values())
    edge = [row for row in rows if 'msedge.exe' in str(row.get('app_name', '')).lower()
            or ('edge' in str(row.get('title', '')).lower() and 'webview' not in str(row.get('title', '')).lower())]
    report['edge_candidates'] = [{'pid': row['pid'], 'window_id': row['window_id'],
                                  'visible': row.get('is_on_screen'), 'minimized': row.get('minimized')}
                                 for row in edge]
    if windows.get('ok') is True and len(edge) == 1:
        candidate = edge[0]
        result = app.call('page_prepare', provider='cua', pid=int(candidate['pid']),
                          window_id=int(candidate['window_id']), strategy={'kind': 'existing_profile'})
        data_out = result.get('observed', {}).get('data', {})
        report['attachment_preflight'] = {
            'ok': result.get('ok') is True,
            'error': result.get('error'),
            'request_id': result.get('request_id'),
            'provider': result.get('provider'),
            'data': {key: data_out.get(key) for key in ('status', 'mode', 'binding_quality', 'binding_route', 'endpoint_access_class')},
        }
        if result.get('ok') is True:
            state = app.call('page_state', provider='cua', pid=int(candidate['pid']),
                             window_id=int(candidate['window_id']))
            tabs = state.get('observed', {}).get('data', {}).get('tabs', [])
            report['page_read'] = {
                'ok': state.get('ok') is True,
                'tab_count': len(tabs),
                'request_id': state.get('request_id'),
                'error': state.get('error'),
            }
    else:
        report['attachment_preflight'] = {
            'attempted': False,
            'reason': 'Need exactly one visible Edge window candidate; refusing ambiguous targets.',
            'candidate_count': len(edge),
        }
    report['completed'] = True
    report['ok'] = (status == 200 and bool(identity.get('authenticated')) and windows.get('ok') is True
                    and report['attachment_preflight'].get('ok') is True
                    and report.get('page_read', {}).get('ok') is True)
    out = ROOT / 'reports' / 'existing-edge-attachment-preflight.json'
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    print(json.dumps({'report': str(out), 'ok': report['ok'], 'caller': identity.get('caller'),
                      'candidates': report['edge_candidates'], 'attempted': 'attachment_preflight' in report and report['attachment_preflight'].get('attempted', True),
                      'preflight': report['attachment_preflight']}))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
