"""一条命令起两个进程：先起请假系统（它同时是 MCP 服务），再起内核。

    python examples/leave/run.py

模型配置用内核仓库根目录的 .env。
"""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
APP, ENGINE = int(os.environ.get('LEAVE_PORT', 8791)), int(os.environ.get('LEAVE_ENGINE_PORT', 8131))


def wait(url, headers, process, name):
    for _ in range(60):
        if process.poll() is not None:
            raise SystemExit(f'{name}没有起来，原因见上面的输出。')
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=1).read()
        except (urllib.error.URLError, OSError):
            time.sleep(.5)
    raise SystemExit(f'{name} 30 秒内没有起来。')


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # 两个口令每次启动换新的：一个给转发层进内核用，一个给内核进 MCP 服务用
    key, token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    data = Path(tempfile.mkdtemp(prefix='leave-'))
    config = {'mcpServers': {'leave': {'url': f'http://127.0.0.1:{APP}/mcp', 'headers': {'Authorization': 'Bearer ${LEAVE_MCP_TOKEN}'}, 'scope_aware': True}}}
    (data/'mcp.json').write_text(json.dumps(config), encoding='utf-8')
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'LEAVE_MCP_TOKEN': token}
    children = []
    try:
        children.append(subprocess.Popen([sys.executable, str(HERE/'app.py')],
                        env={**env, 'LEAVE_ENGINE_KEY': key, 'LEAVE_ENGINE': f'http://127.0.0.1:{ENGINE}', 'LEAVE_PORT': str(APP)}))
        wait(f'http://127.0.0.1:{APP}/', {}, children[0], '请假系统')
        children.append(subprocess.Popen([sys.executable, str(ROOT/'main.py')], cwd=ROOT,
                        env={**env, 'MCP_CONFIG': str(data/'mcp.json'), 'DATA_PATH': str(data), 'WEB_HOST': '127.0.0.1', 'WEB_PORT': str(ENGINE), 'WEB_SHARED_KEY': key}))
        health = json.loads(wait(f'http://127.0.0.1:{ENGINE}/api/health', {'X-Engine-Key': key}, children[1], '内核'))
        print(f"\nMCP 服务：{health['mcp']['leave']}\n对话和运行记录：{data}\n请假系统：http://127.0.0.1:{APP}", flush=True)
        while all(c.poll() is None for c in children):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for c in reversed(children):
            c.terminate()


if __name__ == '__main__':
    main()
