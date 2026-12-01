"""Run a user-authorized Codex analysis pass from an explicit local prompt."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.store import atomic_write, digest, now


@contextmanager
def output_lock(path):
    with path.open('a+b') as stream:
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('此结果正在由另一进程写入') from error
        yield


def failure_reason(process):
    diagnostics = (process.stdout + process.stderr).lower()
    for token in (b'invalid_json_schema', b'context_length_exceeded', b'rate_limit_exceeded',
                  b'usage_limit_reached', b'stream disconnected', b'not logged in'):
        if token in diagnostics:
            return token.decode('ascii')
    return 'codex_failed'


def run_pass(prompt_path, output, schema_path=None, timeout=900, *, reasoning_effort=None):
    prompt = prompt_path.read_text(encoding='utf-8-sig').encode('utf-8')
    if not prompt.strip():
        raise ValueError('输入提示为空')
    schema = schema_path.read_text(encoding='utf-8-sig') if schema_path else None
    if schema is not None:
        json.loads(schema)
    state_path = output.with_name(output.name + '.run.json')
    inputs = {'prompt_sha256': digest(prompt), 'schema_sha256': digest(schema) if schema is not None else None}
    if reasoning_effort is not None:
        inputs['reasoning_effort'] = reasoning_effort
    output.parent.mkdir(parents=True, exist_ok=True)
    with output_lock(output.with_name(output.name + '.lock')):
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {
            'inputs': inputs, 'attempts': []}
        if state['inputs'] != inputs:
            raise ValueError('本结果路径已被其他输入使用，请为新输入指定新路径')
        if output.exists():
            if state.get('result_sha256') != digest(output.read_bytes()):
                raise ValueError('结果文件与运行记录不符，请保留文件并指定新路径')
            last_attempt = state['attempts'][-1]
            if last_attempt['status'] != 'completed':
                last_attempt.update(status='completed', ended_at=now())
                atomic_write(state_path, json.dumps(state, indent=2))
            return 'resumed'
        if state['attempts'] and state['attempts'][-1]['status'] in {'running', 'publishing'}:
            state['attempts'][-1].update(status='failed', reason='interrupted', ended_at=now())
        attempt = {'status': 'running', 'started_at': now()}
        state['attempts'].append(attempt)
        atomic_write(state_path, json.dumps(state, indent=2))
        try:
            executable = shutil.which('codex')
            if not executable:
                raise FileNotFoundError
            with TemporaryDirectory(prefix='my-context-pass-') as folder:
                workdir = Path(folder)
                result = workdir / 'result.txt'
                excluded = ('OPENAI_', 'CHATGPT_', 'CODEX_API_', 'CODEX_APP_TOOLS_PIPE_PATH')
                env = {key: value for key, value in os.environ.items() if not key.upper().startswith(excluded)}
                auth = subprocess.run([executable, 'login', 'status'], cwd=workdir, env=env,
                                      capture_output=True, timeout=20)
                if auth.returncode or b'Logged in using ChatGPT' not in auth.stdout + auth.stderr:
                    attempt['exit_code'] = auth.returncode
                    raise RuntimeError('chatgpt_login_required')
                command = [executable, 'exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
                           '--skip-git-repo-check', '-C', folder, '-s', 'read-only', '--disable', 'shell_tool',
                           '-c', 'web_search="disabled"', '-c', 'approval_policy="never"', '--json', '--color', 'never',
                           '-o', str(result)]
                if reasoning_effort is not None:
                    command.extend(['-c', 'model_reasoning_effort=' + json.dumps(reasoning_effort)])
                if schema is not None:
                    schema_file = workdir / 'schema.json'
                    schema_file.write_text(schema, encoding='utf-8')
                    command.extend(['--output-schema', str(schema_file)])
                process = subprocess.run([*command, '-'], cwd=workdir, env=env, input=prompt,
                                         capture_output=True, timeout=timeout)
                attempt['exit_code'] = process.returncode
                if process.returncode:
                    raise RuntimeError(failure_reason(process))
                if not result.is_file():
                    raise RuntimeError('missing_result')
                content = result.read_text(encoding='utf-8-sig')
                if not content.strip():
                    raise RuntimeError('empty_result')
                if schema is not None:
                    json.loads(content)
            attempt['status'] = 'publishing'
            state['result_sha256'] = digest(content)
            atomic_write(state_path, json.dumps(state, indent=2))
            atomic_write(output, content)
        except (OSError, UnicodeError, json.JSONDecodeError, subprocess.TimeoutExpired, KeyboardInterrupt,
                RuntimeError) as error:
            reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
            attempt.update(status='failed', reason=reason, ended_at=now())
            atomic_write(state_path, json.dumps(state, indent=2))
            raise ValueError(f'本轮分析失败（{reason}），详见 {state_path}') from None
        attempt.update(status='completed', ended_at=now())
        atomic_write(state_path, json.dumps(state, indent=2))
        return 'completed'


def main():
    parser = argparse.ArgumentParser(description='向当前 Codex 登录提交一次已获授权的本地分析输入')
    parser.add_argument('--prompt', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--schema', type=Path)
    parser.add_argument('--timeout', type=int, default=900, help='本轮等待上限（秒）')
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout 必须大于零')
    try:
        status = run_pass(args.prompt, args.output, args.schema, args.timeout)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps({'status': status, 'output': str(args.output)}, ensure_ascii=True))


if __name__ == '__main__':
    main()
