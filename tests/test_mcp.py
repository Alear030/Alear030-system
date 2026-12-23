import asyncio
import json
import sys

from pathlib import Path

import pytest

from mcp_client import McpManager
from mcp_client.mcp_config import McpConfigError,resolve
from tests.conftest import WEB_PROFILE,make_tool
from tests.fake_model import text_reply,tool_reply

FAKE_SERVER = Path(__file__).parent/'fake_mcp_server.py'


def write_config(tmp_path,servers:dict)->Path:
    path = tmp_path/'mcp.json'
    path.write_text(json.dumps({'mcpServers':servers}),encoding='utf-8')
    return path


def fake_entry(**extra)->dict:
    return {'command':sys.executable,'args':[str(FAKE_SERVER)],**extra}


def call(name:str,arguments:dict,call_id:str='c1')->dict:
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


def test_resolve_placeholder_and_type(monkeypatch):
    monkeypatch.setenv('BIZ_TOKEN','t0k')
    got = resolve('biz',{'url':'https://x/mcp','headers':{'Authorization':'Bearer ${BIZ_TOKEN}'}})
    assert got['type'] == 'http' and got['headers'] == {'Authorization':'Bearer t0k'}
    assert resolve('site',{'command':'python','args':['s.py']})['type'] == 'stdio'
    monkeypatch.delenv('NOPE_VAR',raising=False)
    with pytest.raises(McpConfigError):
        resolve('biz',{'url':'https://x/${NOPE_VAR}'})
    with pytest.raises(McpConfigError):
        resolve('bad name',{'command':'x'})


def test_connect_register_call_and_stop(tmp_path,monkeypatch):
    asyncio.run(_connect_register_call_and_stop(tmp_path,monkeypatch))


async def _connect_register_call_and_stop(tmp_path,monkeypatch):
    monkeypatch.delenv('NOPE_VAR',raising=False)
    tool = make_tool()
    manager = McpManager(tool,write_config(tmp_path,{
        'fake':fake_entry(),
        'off':{**fake_entry(),'enabled':False},
        'needs_key':{'url':'https://x/mcp','headers':{'Authorization':'${NOPE_VAR}'}},
        'broken':{'command':sys.executable,'args':['-c','import sys; sys.exit(3)']},
    }))
    await manager.start()
    try:
        assert manager.status['fake'] == {'state':'connected','tools':3,'error':None}
        assert 'off' not in manager.status
        assert manager.status['needs_key']['state'] == 'skipped'
        assert manager.status['broken']['state'] == 'error'
        # 服务自报的使用说明记下来，拼系统提示用
        assert manager.instructions == {'fake':'假服务的使用说明'}

        # 只有开了 mcp_tool 的身份看得到；参数说明原样用远端的 JSON Schema
        names = {t['function']['name'] for t in tool.get_tools(['mcp_tool'])}
        assert names == {'mcp__fake__echo','mcp__fake__fail','mcp__fake__info'}
        assert not any(t['function']['name'].startswith('mcp__') for t in tool.get_tools(['basic_tool']))
        echo_schema = tool.tool_list['mcp__fake__echo']['parameters']
        assert echo_schema['required'] == ['text']

        ok = await tool.match_tool(call('mcp__fake__echo',{'text':'你好'}),['mcp_tool'])
        assert ok.tool_call_state == 'success'
        assert ok.tool_call_result == {'role':'tool','tool_call_id':'c1','content':'remote:你好'}

        info = await tool.match_tool(call('mcp__fake__info',{'project':'osce'}),['mcp_tool'])
        assert json.loads(info.tool_call_result['content'])['project'] == 'osce'

        # 远端报错：状态是 error，原话交给模型
        bad = await tool.match_tool(call('mcp__fake__fail',{},'c2'),['mcp_tool'])
        assert bad.tool_call_state == 'error' and bad.tool_call_id == 'c2'
        assert bad.tool_call_error['error'] == 'remote_tool_error'
        assert '远端炸了' in bad.tool_call_error['message']

        # 没授权的身份调不动
        denied = await tool.match_tool(call('mcp__fake__echo',{'text':'x'}),['basic_tool'])
        assert denied.tool_call_error['error'] == 'tool_not_found'
    finally:
        await manager.stop()

    # 关掉之后工具摘干净，模型不会再看到失效的工具
    assert not [n for n in tool.tool_list if n.startswith('mcp__')]
    assert manager.status['fake']['state'] == 'closed'
    assert manager.instructions == {}


def test_no_config_is_fine(tmp_path):
    manager = McpManager(make_tool(),tmp_path/'missing.json')

    async def scenario():
        await manager.start()
        await manager.stop()

    asyncio.run(scenario())
    assert manager.status == {}


# 整条路：模型要 MCP 工具 → 远端执行 → 结果回给模型 → 模型收尾
def test_loop_uses_mcp_tool(make_system,tmp_path):
    script = [
        tool_reply([('t1','mcp__fake__echo',{'text':'R-05'})]),
        text_reply('查到了'),
    ]
    system,fake = make_system(script,mcp_config=write_config(tmp_path,{'fake':fake_entry()}))

    async def scenario():
        await system.mcp.start()
        try:
            session = await system.sessions.create('web')
            await system.loop.run_loop(session,'查一下')
            return session
        finally:
            await system.mcp.stop()

    session = asyncio.run(scenario())
    tool_msgs = [m for m in session.message_list if m.get('role') == 'tool']
    assert tool_msgs[0]['content'] == 'remote:R-05'
    assert session.message_list[-1]['content'] == '查到了'
    # 模型第一次调用时拿到的 tools 里有远端工具
    sent = {t['function']['name'] for t in fake.calls[0]['tools']}
    assert 'mcp__fake__echo' in sent
