"""权限边界的测试，不需要模型：python -m pytest examples/leave"""
import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
os.environ.update(LEAVE_ENGINE_KEY='engine-key', LEAVE_MCP_TOKEN='mcp-token')

import app as leave  # noqa: E402
from mcp.shared.memory import create_connected_server_and_client_session as connect  # noqa: E402
from store import Denied, Store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def call(tool, args, scope):
    async def go():
        async with connect(leave.mcp._mcp_server) as session:
            return await session.call_tool(tool, args, meta={'scope': scope} if scope else None)
    return asyncio.run(go())


def test_tools_only_return_what_the_user_may_see():
    mine = call('list_requests', {}, 'zhou')
    assert not mine.isError and '周行' in str(mine.content) and '林悦' not in str(mine.content)
    assert call('read_request', {'id': 1108}, 'zhou').isError
    assert not call('read_request', {'id': 1108}, 'shen').isError
    assert call('list_requests', {}, None).isError


def test_reject_needs_reason_and_manager():
    store = Store()
    with pytest.raises(ValueError):
        store.decide('shen', 1107, False, '太短')
    with pytest.raises(Denied):
        store.decide('zhou', 1107, True)
    assert store.decide('shen', 1107, False, '请补充办理时间')['status'] == '已退回'


def test_proxy_writes_identity_itself(monkeypatch):
    seen = []

    def engine(request):
        seen.append(request)
        return httpx.Response(200, json={'ok': True})
    monkeypatch.setattr(leave, 'client', httpx.AsyncClient(transport=httpx.MockTransport(engine)))
    web = TestClient(leave.build(), base_url='http://127.0.0.1:8791')
    assert web.post('/api/agent/sessions', json={}).status_code == 401
    web.post('/api/login', json={'user': 'zhou'})
    assert web.post('/api/agent/sessions', json={}, headers={'X-Share-Scope': 'shen', 'X-Engine-Key': 'x'}).status_code == 200
    assert seen[0].headers['x-share-scope'] == 'zhou' and seen[0].headers['x-engine-key'] == 'engine-key'
    assert web.get('/api/agent/health').status_code == 404
    assert web.post('/api/agent/sessions', json={}, headers={'Origin': 'https://other.example'}).status_code == 403
    assert len(seen) == 1
    assert web.post('/mcp', json={}).status_code == 401
