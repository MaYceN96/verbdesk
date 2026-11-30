"""Isolated natural CUA idle expiry and sustained multi-caller acceptance."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time
import traceback
from typing import cast
from uuid import uuid4
import ctypes as C
from ctypes import wintypes as W

import psutil

from verify_cua_recovery import App, CuaDriverProvider, Daemon, ROOT
from verify_input_verbs import InputFixture
from verify_gui_verbs import read_edit


def owned_window(pid: int) -> int:
    user = C.windll.user32
    found = []
    @C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    def visit(hwnd, _):
        owner = W.DWORD()
        user.GetWindowThreadProcessId(W.HWND(hwnd), C.byref(owner))
        if owner.value == pid and user.IsWindowVisible(W.HWND(hwnd)):
            found.append(int(hwnd))
        return True
    user.EnumWindows(visit, 0)
    if len(found) != 1:
        raise RuntimeError(f'expected exactly one visible top-level HWND for owned PID {pid}; got {found}')
    return found[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--smoke', action='store_true', help='run only a short four-caller isolation smoke test')
    parser.add_argument('--duration', type=int, default=150, help='sustained four-caller load duration in seconds')
    parser.add_argument('--idle-wait', type=int, default=370, help='no-touch wait beyond the driver-reported idle expiry')
    args = parser.parse_args()
    if args.duration < 1 or args.idle_wait < 1:
        parser.error('durations must be positive')
    tag = uuid4().hex[:8]
    folder = ROOT / 'reports' / f'cua-idle-multicaller-{datetime.now():%Y%m%d-%H%M%S}-{tag}'
    folder.mkdir()
    report_path = folder / 'result.json'
    report = {'schema': 'desktop-verbs.cua-idle-multicaller.v1', 'completed': False,
              'scope': 'isolated CUA daemon only; natural no-touch idle wait; owned Win32 fixtures; four independent callers'}
    daemon = Daemon(folder, tag)
    app = None
    idle_browser = None
    idle_browser_start = None
    idle_session = None
    fixtures = []
    traced = []
    trace_lock = threading.Lock()
    processes = {}

    def save():
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')

    def record(name, assertions, **evidence):
        row = {'name': name, 'assertions': assertions, 'passed': bool(assertions) and all(assertions.values()), **evidence}
        report.setdefault('cases', []).append(row)
        save()
        return row

    def attach_trace(child, caller):
        provider = cast(CuaDriverProvider, child.providers['cua'])
        original = provider.run_json
        def invoke(argv, timeout_s=None):
            payload = json.loads(argv[2]) if len(argv) > 2 and argv[2].startswith('{') else {}
            if argv[1] in ('get_session', 'start_session', 'get_window_state', 'set_value', 'end_session', 'browser_prepare'):
                with trace_lock:
                    traced.append({'caller': caller, 'tool': argv[1], 'session': payload.get('session'),
                                   'window_id': payload.get('window_id')})
            return original(argv, timeout_s)
        provider.run_json = invoke
        return provider

    def track_tree(pid):
        try:
            root = psutil.Process(pid)
            for proc in [root, *root.children(recursive=True)]:
                processes[proc.pid] = (proc, proc.create_time())
        except psutil.NoSuchProcess:
            pass

    def run_multi(duration, rounds=None):
        names = [f'caller-{i}' for i in range(4)]
        states = {}
        start_gate = threading.Barrier(len(names))
        deadline = None if rounds is not None else time.monotonic() + duration
        for index, name in enumerate(names):
            fixture = InputFixture(f'{tag}-{name}')
            fixtures.append(fixture)
            child = app.for_caller(name)
            provider = attach_trace(child, name)
            hwnd = fixture.handles['target']
            snap = child.call('snapshot', provider='cua', pid=os.getpid(), window_id='w-' + str(hwnd),
                              session=f'load-{tag}', interactive_only=False, max_elements=400)
            if snap.get('ok') is not True:
                raise RuntimeError(f'{name} snapshot failed: {snap.get("error")}')
            refs = snap.get('observed', {}).get('refs', [])
            edit = next((item for item in refs if str(item.get('role', '')).lower() in ('textfield', 'edit', 'textbox')) , None)
            if edit is None or not edit.get('ref_version'):
                raise RuntimeError(f'{name} snapshot did not return a versioned editable ref')
            states[name] = {'fixture': fixture, 'provider': provider, 'ref': edit, 'window_id': 'w-' + str(hwnd),
                            'scope': next((row['session'] for row in reversed(traced)
                                           if row['caller'] == name and row['tool'] == 'get_window_state'), None),
                            'results': [], 'errors': [], 'start': None, 'finish': None}
        sessions = {name: states[name]['scope'] for name in names}
        sessions_unique = len(set(sessions.values())) == len(names) and all(sessions.values())
        stores_unique = len({id(app._callers[name].store) for name in names}) == len(names)
        # Produce an actually mismatched version: identical controls can legitimately yield
        # the same stable anchor string in different caller-local stores.
        refreshed = app.call('snapshot', caller='caller-0', provider='cua', pid=os.getpid(),
                             window_id=states['caller-0']['window_id'], session=f'load-{tag}',
                             interactive_only=False, max_elements=400)
        if refreshed.get('ok') is not True:
            raise RuntimeError(f'caller-0 version refresh failed: {refreshed.get("error")}')
        refreshed_ref = next((item for item in refreshed.get('observed', {}).get('refs', [])
                              if str(item.get('role', '')).lower() in ('textfield', 'edit', 'textbox')), None)
        if not refreshed_ref or refreshed_ref.get('ref_version', 0) <= states['caller-0']['ref']['ref_version']:
            raise RuntimeError('caller-0 did not receive a newer ref version')
        states['caller-0']['ref'] = refreshed_ref
        before_foreign = read_edit(states['caller-1']['fixture'].handles['edit'])
        n_trace = len(traced)
        foreign = app.call('set_value', caller='caller-1', provider='cua', pid=os.getpid(),
                           window_id=states['caller-1']['window_id'], session=f'load-{tag}',
                           ref=refreshed_ref['ref'], ref_version=refreshed_ref['ref_version'],
                           value='foreign-ref-must-not-land')
        foreign_no_dispatch = not any(row['tool'] == 'set_value' for row in traced[n_trace:])
        foreign_unchanged = read_edit(states['caller-1']['fixture'].handles['edit']) == before_foreign
        foreign_rejected = foreign.get('error', {}).get('code') == 'stale_ref'
        if not rounds:
            report['multi_caller_setup'] = {'sessions': sessions, 'stores_unique': stores_unique,
                                            'foreign_receipt': foreign, 'foreign_dispatch_absent': foreign_no_dispatch,
                                            'foreign_version': refreshed_ref['ref_version']}
        if rounds is not None:
            for seq in range(1, rounds + 1):
                for name in names:
                    state = states[name]
                    marker = f'{name}-{seq}-{tag}'
                    receipt = app.call('set_value', caller=name, provider='cua', pid=os.getpid(),
                                       window_id=state['window_id'], session=f'load-{tag}',
                                       ref=state['ref']['ref'], ref_version=state['ref']['ref_version'], value=marker)
                    actual = read_edit(state['fixture'].handles['edit'])
                    state['results'].append({'ok': receipt.get('ok') is True, 'native_readback': actual == marker})
                    if receipt.get('ok') is not True or actual != marker:
                        state['errors'].append({'receipt': receipt, 'readback': actual, 'expected': marker})
            metrics = {name: {'successes': sum(x['ok'] and x['native_readback'] for x in state['results']),
                              'attempts': len(state['results']), 'errors': state['errors']}
                       for name, state in states.items()}
            checks = {f'{name}_all_smoke_writes': metrics[name]['successes'] == rounds and not metrics[name]['errors']
                      for name in names}
            checks.update({'four_distinct_provider_sessions': bool(sessions_unique), 'four_independent_anchor_stores': stores_unique,
                           'foreign_ref_not_dispatched': foreign_no_dispatch and foreign_rejected,
                           'foreign_target_unchanged': foreign_unchanged and foreign_rejected})
            record('multi_caller_smoke', checks, rounds=rounds, sessions=sessions, callers=metrics,
                   shared_desktop_queue=app._write_lock.describe())
            return metrics
        if rounds is None:
            deadline = time.monotonic() + duration

        def worker(name):
            state = states[name]
            seq = 0
            start_gate.wait(timeout=10)
            state['start'] = time.monotonic()
            try:
                while (seq < rounds) if rounds is not None else (time.monotonic() < deadline):
                    seq += 1
                    marker = f'{name}-{seq}-{tag}'
                    started = time.monotonic()
                    receipt = app.call('set_value', caller=name, provider='cua', pid=os.getpid(),
                                       window_id=state['window_id'], session=f'load-{tag}',
                                       ref=state['ref']['ref'], ref_version=state['ref']['ref_version'], value=marker)
                    latency = time.monotonic() - started
                    actual = read_edit(state['fixture'].handles['edit'])
                    state['results'].append({'ok': receipt.get('ok') is True,
                                             'native_readback': actual == marker, 'latency_s': round(latency, 4)})
                    if receipt.get('ok') is not True or actual != marker:
                        state['errors'].append({'receipt': receipt, 'readback': actual, 'expected': marker})
                    if rounds is not None:
                        time.sleep(0.15)
                    else:
                        time.sleep(0.65)
            except Exception:
                state['errors'].append({'exception': traceback.format_exc()})
            finally:
                state['finish'] = time.monotonic()

        with ThreadPoolExecutor(max_workers=len(names), thread_name_prefix='cua-caller') as pool:
            futures = [pool.submit(worker, name) for name in names]
            for future in futures:
                future.result(timeout=max(30, duration + 30))
        metrics = {name: {'successes': sum(x['ok'] and x['native_readback'] for x in state['results']),
                          'attempts': len(state['results']), 'errors': state['errors'],
                          'span_s': round(state['finish'] - state['start'], 2),
                          'mean_latency_s': round(sum(x['latency_s'] for x in state['results']) / max(1, len(state['results'])), 4)}
                   for name, state in states.items()}
        if rounds is None:
            caller_assertions = {f'{name}_active_for_duration': metrics[name]['span_s'] >= duration - 2 for name in names}
            caller_assertions.update({f'{name}_has_sustained_writes': metrics[name]['successes'] >= 8 for name in names})
        else:
            caller_assertions = {f'{name}_all_smoke_writes': metrics[name]['successes'] == rounds for name in names}
        caller_assertions.update({f'{name}_zero_errors': not metrics[name]['errors'] for name in names})
        caller_assertions.update({'four_distinct_provider_sessions': bool(sessions_unique), 'four_independent_anchor_stores': stores_unique,
                                  'foreign_ref_not_dispatched': foreign_no_dispatch and foreign_rejected,
                                  'foreign_target_unchanged': foreign_unchanged and foreign_rejected})
        record('multi_caller_smoke' if rounds is not None else 'sustained_multi_caller_load', caller_assertions,
               duration_s=duration if rounds is None else None, rounds=rounds, sessions=sessions, callers=metrics,
               shared_desktop_queue=app._write_lock.describe())
        return metrics

    try:
        daemon_report = daemon.start()
        report['daemon_ready'] = daemon_report.get('exit_code') == 0
        if not report['daemon_ready']:
            raise RuntimeError('isolated daemon did not pass startup health')
        base_provider = CuaDriverProvider(str(daemon.exe), socket=daemon.socket, timeout_s=30)
        app = App(providers={'cua': base_provider}, order=['cua'])
        if args.smoke:
            run_multi(0, rounds=2)
        else:
            idle_child = app.for_caller('natural-idle')
            provider = attach_trace(idle_child, 'natural-idle')
            idle_label = f'idle-{tag}'
            prepared = idle_child.call('page_prepare', provider='cua', allow_launch=True,
                                       profile={'mode': 'isolated_new'}, session=idle_label)
            if prepared.get('ok') is not True:
                raise RuntimeError(f'isolated browser_prepare failed: {prepared.get("error")}')
            idle_browser = int(prepared['observed']['data']['prepared_pid'])
            proc = psutil.Process(idle_browser)
            idle_browser_start = proc.create_time()
            idle_scope = next((row['session'] for row in reversed(traced)
                               if row['caller'] == 'natural-idle' and row['tool'] == 'browser_prepare'), None)
            if not idle_scope:
                raise RuntimeError('could not identify exact provider lifecycle session')
            idle_window = owned_window(idle_browser)
            bound = idle_child.call('page_state', provider='cua', pid=idle_browser, window_id=idle_window,
                                    session=idle_label)
            if bound.get('ok') is not True:
                raise RuntimeError(f'initial browser binding failed: {bound.get("error")}')
            idle_started = time.monotonic()
            expiry = float(prepared['observed']['data'].get('lifecycle', {}).get('idle_expires_in_seconds', 0))
            report['natural_idle'] = {'browser_pid': idle_browser, 'browser_create_time': idle_browser_start,
                                      'window_id': idle_window, 'provider_session': idle_scope,
                                      'idle_expires_in_seconds': expiry, 'last_call_monotonic': idle_started}
            save()
            if expiry <= 0:
                raise RuntimeError('driver did not report a positive natural idle expiry interval')
            wait_s = max(args.idle_wait, int(expiry) + 10)
            report['natural_idle']['no_touch_wait_s'] = wait_s
            report['natural_idle']['wait_started'] = datetime.now().astimezone().isoformat()
            save()
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                remaining = max(0, deadline - time.monotonic())
                time.sleep(min(2, remaining))
                try:
                    current = psutil.Process(idle_browser)
                    if current.create_time() != idle_browser_start:
                        report['natural_idle']['pid_reused'] = True
                        break
                except psutil.NoSuchProcess:
                    break
            try:
                current = psutil.Process(idle_browser)
                same_browser_alive = current.create_time() == idle_browser_start
            except psutil.NoSuchProcess:
                same_browser_alive = False
            try:
                status = provider.run_json(provider._argv('get_session', {'session': idle_scope}), timeout_s=20)
            except Exception as exc:
                status = {'state': 'ended', 'active': False, 'error': str(exc)}
            report['natural_idle']['after_wait'] = status
            lost = status.get('active') is False or status.get('state') in ('ended', 'expired', 'idle_expired')
            record('natural_browser_idle_expiry', {
                'wait_exceeded_reported_expiry': wait_s >= expiry,
                'original_browser_process_exited': not same_browser_alive,
                'provider_session_idle_expired': lost,
                'pid_not_reused': not report['natural_idle'].get('pid_reused', False),
            }, wait_s=wait_s, reported_expiry_s=expiry, browser_pid=idle_browser, session_status=status)
            trace_start = len(traced)
            stale_binding = idle_child.call('page_state', provider='cua', pid=idle_browser, window_id=idle_window,
                                            session=idle_label)
            report['natural_idle']['stale_binding_read'] = stale_binding
            recovery_trace = traced[trace_start:]
            report['natural_idle']['recovery_trace'] = recovery_trace
            restarted_session = any(row['tool'] == 'start_session' and row['session'] == idle_scope for row in recovery_trace)
            report['natural_idle']['stale_binding_refused_or_recovered'] = stale_binding.get('ok') is True or stale_binding.get('error', {}).get('code') in ('unsupported_action', 'stale_ref', 'provider_unavailable')
            record('safe_read_after_natural_expiry', {
                'same_named_session_restarted': restarted_session,
                'stale_binding_not_claimed_as_live': stale_binding.get('ok') is False,
                'explicit_rebind_required': stale_binding.get('error', {}).get('code') in ('unsupported_action', 'stale_ref', 'provider_unavailable'),
            }, receipt=stale_binding, recovery_trace=recovery_trace)
            renewed = idle_child.call('page_prepare', provider='cua', allow_launch=True,
                                      profile={'mode': 'isolated_new'}, session=idle_label)
            if renewed.get('ok') is not True:
                raise RuntimeError(f'new isolated browser launch after idle expiry failed: {renewed.get("error")}')
            new_pid = int(renewed['observed']['data']['prepared_pid'])
            track_tree(new_pid)
            new_hwnd = owned_window(new_pid)
            new_bind = idle_child.call('page_state', provider='cua', pid=new_pid, window_id=new_hwnd, session=idle_label)
            record('fresh_browser_rebind_after_idle_expiry', {
                'new_browser_process': new_pid != idle_browser,
                'browser_bound': new_bind.get('ok') is True,
                'session_scope_preserved': next((row['session'] for row in reversed(traced)
                                                  if row['caller'] == 'natural-idle' and row['tool'] == 'browser_prepare'), None) == idle_scope,
            }, old_pid=idle_browser, new_pid=new_pid, receipt=new_bind)
            idle_browser = new_pid
            run_multi(args.duration)
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        for name, fixture in enumerate(fixtures):
            try:
                report.setdefault('fixture_cleanup', []).append({'index': name, 'ok': fixture.close()})
            except Exception:
                report.setdefault('fixture_cleanup', []).append({'index': name, 'ok': False, 'error': traceback.format_exc()})
        if idle_browser:
            track_tree(idle_browser)
        try:
            report['daemon_cleanup'] = daemon.close()
        except Exception:
            report['daemon_cleanup'] = False
            report['daemon_cleanup_error'] = traceback.format_exc()
        for proc, create_time in list(processes.values()):
            try:
                if proc.is_running() and proc.create_time() == create_time:
                    proc.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs([p for p, _ in processes.values()], timeout=4)
        for proc in alive:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=3)
        report['owned_process_cleanup'] = {'tracked_pids': sorted(processes), 'remaining_pids': [p.pid for p in alive],
                                           'verified': not alive}
        report['trace_summary'] = {'calls': len(traced), 'tools': {tool: sum(1 for row in traced if row['tool'] == tool)
                                                                     for tool in sorted({row['tool'] for row in traced})}}
        report['completed'] = True
        report['ok'] = ('error' not in report and report.get('daemon_ready') and report.get('daemon_cleanup')
                        and report.get('owned_process_cleanup', {}).get('verified')
                        and all(row.get('ok') for row in report.get('fixture_cleanup', []))
                        and all(case['passed'] for case in report.get('cases', []))
                        and (args.smoke or len(report.get('cases', [])) >= 4))
        save()
        print(json.dumps({'report': str(report_path), 'ok': report['ok'],
                          'cases': [(case['name'], case['passed']) for case in report.get('cases', [])],
                          'duration_s': args.duration, 'trace_calls': len(traced), 'error': report.get('error')}))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
