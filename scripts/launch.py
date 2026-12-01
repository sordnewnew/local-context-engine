"""Start/reuse a loopback server independently of the shell that opens the app."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import subprocess
import socket
import sys
import time
import urllib.error
import urllib.request
import webbrowser
import uuid

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from app.store import atomic_write
_owned_processes = {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(port, path, payload=None, token=None, timeout=2):
    headers = {}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    if token:
        headers['X-CSRF-Token'] = token
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}',
                                 data=None if payload is None else json.dumps(payload).encode(), headers=headers)
    # Local traffic must not follow environment proxies or redirects.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=timeout) as response:
        if response.geturl() != req.full_url:
            raise RuntimeError('本地服务发生了异常跳转')
        return json.load(response)


def health(port):
    try:
        info = request(port, '/api/health')
        return info if isinstance(info, dict) and info.get('app') == 'my-context' and isinstance(info.get('home'), str) and isinstance(info.get('pid'), int) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def same_home(info, home):
    return info and info.get('app') == 'my-context' and Path(info.get('home', '')).resolve() == Path(home).resolve()


def port_busy(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.5):
            return True
    except OSError:
        return False


@contextlib.contextmanager
def launch_lock(home, port):
    path = Path(home) / '.local' / f'launch-{port}.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        stream.seek(0, 2)
        if not stream.tell():
            stream.write(b'0')
            stream.flush()
        deadline = time.monotonic() + 25
        while True:
            stream.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('另一次启动仍未完成，请稍后重试')
                time.sleep(.15)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def launch_server(home=BASE, port=8765, open_browser=True):
    home = Path(home).resolve()
    if not 1 <= int(port) <= 65535:
        raise ValueError('端口必须在 1–65535 之间')
    home.mkdir(parents=True, exist_ok=True)
    with launch_lock(home, port):
        info = health(port)
        if info:
            if not same_home(info, home):
                raise RuntimeError('这个端口正在使用另一个资料目录；请指定其他端口')
            result = {'running': True, 'reused': True, 'pid': info['pid'], 'url': f'http://127.0.0.1:{port}'}
        else:
            if port_busy(port):
                raise RuntimeError(f'端口 {port} 已被其他程序占用，请选择其他端口')
            launch_id = uuid.uuid4().hex
            log_path = home / '.local' / 'server.log'
            options = {'cwd': str(BASE), 'stdin': subprocess.DEVNULL, 'close_fds': True,
                       'env': {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'OTEL_SDK_DISABLED': 'true', 'MYCONTEXT_LAUNCH_ID': launch_id}}
            if os.name == 'nt':
                options['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                options['start_new_session'] = True
            with log_path.open('ab') as log:
                process = subprocess.Popen([sys.executable, '-m', 'app.cli', 'serve', '--home', str(home), '--port', str(port)],
                                           stdout=log, stderr=log, **options)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                info = health(port)
                if same_home(info, home) and info.get('launch_id') == launch_id:
                    state = {'pid': info['pid'], 'launcher_pid': process.pid, 'home': str(home), 'port': port}
                    atomic_write(home / '.local' / f'server-{port}.json', json.dumps(state))
                    result = {'running': True, 'reused': False, 'pid': info['pid'], 'url': f'http://127.0.0.1:{port}'}
                    _owned_processes[info['pid']] = process
                    break
                if process.poll() is not None:
                    raise RuntimeError(f'服务启动失败，详情见 {log_path}')
                time.sleep(.2)
            else:
                # Terminate only the process this launch just created.
                process.terminate()
                raise RuntimeError(f'服务启动超时，详情见 {log_path}')
        if open_browser:
            webbrowser.open(result['url'])
        return result


def stop_server(home=BASE, port=8765):
    home = Path(home).resolve()
    with launch_lock(home, port):
        info = health(port)
        if not info:
            return {'stopped': True, 'was_running': False}
        if not same_home(info, home):
            raise RuntimeError('端口不属于这个资料目录，未停止其他服务')
        token = request(port, '/api/session')['csrf']
        request(port, '/api/server/stop', {}, token)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            current = health(port)
            if not current or current.get('pid') != info['pid']:
                process = _owned_processes.pop(info['pid'], None)
                if process is not None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        _owned_processes[info['pid']] = process
                return {'stopped': True, 'was_running': True}
            time.sleep(.2)
        raise RuntimeError('服务仍在完成当前请求，请稍后再试')


def main():
    parser = argparse.ArgumentParser(description='打开或停止 My Context 本地应用')
    parser.add_argument('--home', default=str(BASE))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--stop', action='store_true')
    args = parser.parse_args()
    try:
        result = stop_server(args.home, args.port) if args.stop else launch_server(args.home, args.port, not args.no_open)
        print(json.dumps(result, ensure_ascii=True))
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
