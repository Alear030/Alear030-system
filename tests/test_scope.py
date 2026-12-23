"""访问范围（分享链接的受限访客）：

- 前面的代理带 X-Share-Scope 开对话，范围记在对话上、落盘，读回时还在；之后这场对话的请求要带同一个范围
- 受限对话只看得到声明了 scope_ok 的引擎工具（report_issue 不是）和 scope_aware 的外部服务
- 调外部服务时范围放在 MCP 请求的 _meta 里，不在参数里；系统提示里换成服务按范围给的说明
"""
import asyncio
import json
import socket
import sys
import threading
import time

from pathlib import Path

import httpx
import pytest
import uvicorn

from tool import tool as global_tool
from web import create_app

from tests.fake_model import text_reply,tool_reply

HERE = Path(__file__).parent


def write_config(tmp_path)->Path:
    path = tmp_path/'mcp.json'
    path.write_text(json.dumps({'mcpServers':{
        'aware':{'command':sys.executable,'args':[str(HERE/'fake_scoped_mcp_server.py')],'scope_aware':True},
        'plain':{'command':sys.executable,'args':[str(HERE/'fake_mcp_server.py')]},
    }}),encoding='utf-8')
    return path


def call(name:str,arguments:dict,call_id:str='c1')->dict:
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


def test_report_issue_hidden_for_scoped():
    import tool.tools  # noqa: F401  注册引擎自带工具
    assert 'report_issue' in {t['function']['name'] for t in global_tool.get_tools(['basic_tool'])}
    assert global_tool.get_tools(['basic_tool'],scoped=True) == []
    tcr = asyncio.run(global_tool.match_tool(call('report_issue',{'kind':'other','detail':'x'}),['basic_tool'],scoped=True))
    assert tcr.tool_call_error['error'] == 'tool_not_found'


def test_scope_reaches_mcp_and_prompt(make_system,tmp_path):
    script = [tool_reply([('t1','mcp__aware__where',{'text':'hi'})]),text_reply('好')]
    system,fake = make_system(script,mcp_config=write_config(tmp_path))

    async def scenario():
        await system.mcp.start()
        try:
            assert system.mcp.status['aware']['state'] == system.mcp.status['plain']['state'] == 'connected'
            # lifespan 里连完 MCP 会重拼一次身份的系统提示，这里照做
            agent = system.agents.get('web')
            agent.system_prompt = system.prompt.build_prompt(agent)
            prompt = await system.scoped_prompt(system.agents.get('web'),'attendance')
            assert '受限的说明：只开放 attendance' in prompt
            # 不受限那份目录、不守范围的服务的说明，都不进受限对话
            assert '全部项目目录' not in prompt and '假服务的使用说明' not in prompt
            assert 'report_issue' not in prompt

            scoped = await system.sessions.create('web',scope='attendance',system_prompt=prompt)
            plain = await system.sessions.create('web')
            assert '全部项目目录' in plain.message_list[0]['content']
            assert scoped.message_list[0]['content'] == prompt

            await system.loop.run_loop(scoped,'看看')
            # 模型拿到的工具表：只有守范围的服务，引擎自带的 basic_tool 一个都没有
            names = {t['function']['name'] for t in fake.calls[0]['tools']}
            assert names == {'mcp__aware__where'}
            assert 'scope' not in json.dumps(fake.calls[0]['tools'][0]['function']['parameters'])
            result = [m for m in scoped.message_list if m['role'] == 'tool'][0]['content']
            assert result.startswith('scope=attendance text=hi')

            # 不受限的对话：不带范围
            tcr = await system.tool.match_tool(call('mcp__aware__where',{}),['mcp_tool'],session=plain)
            assert tcr.tool_call_result['content'] == 'scope=None text='
            # 受限对话调不守范围的服务：看不到，硬调也不执行
            tcr = await system.tool.match_tool(call('mcp__plain__echo',{'text':'x'}),['mcp_tool'],session=scoped,scoped=True)
            assert tcr.tool_call_error['error'] == 'tool_not_found'
            # 工具表那层漏过来也不发出去
            proxy = system.tool.tool_list['mcp__plain__echo']['function']
            with pytest.raises(RuntimeError):
                await proxy({'text':'x'},runtime=type('R',(),{'session':scoped})())

            # 读回：范围还在
            sid = scoped.session_id
            system.sessions.sessions.pop(sid)
            assert system.sessions.get(sid).scope == 'attendance'
            assert json.loads(scoped.session_path.read_text(encoding='utf-8').splitlines()[0])['scope'] == 'attendance'
        finally:
            await system.mcp.stop()

    asyncio.run(scenario())


@pytest.fixture
def server(make_system,tmp_path):
    system,fake = make_system(lambda params:text_reply('好'),mcp_config=write_config(tmp_path))
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0))
        port = probe.getsockname()[1]
    uv_server = uvicorn.Server(uvicorn.Config(create_app(system,shared_key=''),host='127.0.0.1',port=port,log_level='warning',timeout_graceful_shutdown=1))
    thread = threading.Thread(target=uv_server.run,daemon=True)
    thread.start()
    deadline = time.time()+20
    while not uv_server.started:
        assert time.time() < deadline,'服务没起来'
        time.sleep(0.02)
    yield f'http://127.0.0.1:{port}',system
    uv_server.should_exit = True
    thread.join(timeout=10)


def test_scope_header_over_http(server):
    base,system = server
    A = {'X-Share-Scope':'attendance'}

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            created = await client.post('/api/sessions',json={},headers=A)
            assert created.status_code == 201
            sid = created.json()['session_id']
            session = system.sessions.get(sid)
            assert session.scope == 'attendance'
            assert '受限的说明：只开放 attendance' in session.message_list[0]['content']

            # 同一范围才认；不带、带别的范围、格式不对，都当这场对话不存在
            assert (await client.get(f'/api/sessions/{sid}',headers=A)).status_code == 200
            assert (await client.get(f'/api/sessions/{sid}')).status_code == 404
            assert (await client.get(f'/api/sessions/{sid}',headers={'X-Share-Scope':'osce'})).status_code == 404
            assert (await client.get(f'/api/sessions/{sid}',headers={'X-Share-Scope':'a b'})).status_code == 404
            assert (await client.post(f'/api/sessions/{sid}/messages',json={'content':'hi'})).status_code == 404
            assert (await client.post(f'/api/sessions/{sid}/feedback',json={'rating':'up'},headers={'X-Share-Scope':'osce'})).status_code == 404
            assert (await client.get(f'/api/sessions/{sid}/events')).status_code == 404
            assert (await client.post(f'/api/sessions/{sid}/messages',json={'content':'hi'},headers=A)).status_code == 202

            # 普通对话：带了范围的请求也接不走它
            plain = (await client.post('/api/sessions',json={})).json()['session_id']
            assert system.sessions.get(plain).scope is None
            assert (await client.get(f'/api/sessions/{plain}')).status_code == 200
            assert (await client.get(f'/api/sessions/{plain}',headers=A)).status_code == 404

            # 范围头格式不对：开不了对话
            assert (await client.post('/api/sessions',json={},headers={'X-Share-Scope':'../x'})).status_code == 400
            assert (await client.post('/api/sessions',json={},headers={'X-Share-Scope':''})).status_code == 400

    asyncio.run(scenario())
