"""交给浏览器执行的工具：声明、转发、等结果、执行端规则、超时、读回。真的起 HTTP 服务，用 HTTP 客户端扮浏览器。"""
import asyncio
import json

import httpx
import pytest

from session.client_tools import ClientToolError,validate_specs
from tests.test_web import server  # noqa: F401  复用起服务的 fixture
from tests.fake_model import text_reply,tool_reply


PAGE_TOOLS = [
    {'name':'page_title','description':'读当前页面标题','parameters':{'type':'object','properties':{}}},
    {'name':'page_click','description':'点一个控件','parameters':{'type':'object','properties':{'target':{'type':'string'}},'required':['target']},'timeout':2},
]


def test_validate_specs():
    specs = validate_specs(PAGE_TOOLS,reserved={'echo'})
    assert specs['page_click']['timeout'] == 2 and specs['page_title']['timeout'] == 30
    for bad in [
        [{'name':'echo'}],                                  # 和服务端工具重名
        [{'name':'mcp__site__read'}],                       # 冒充 MCP 工具
        [{'name':'1abc'}],                                  # 名字不合规
        [{'name':'a'},{'name':'a'}],                        # 重复
        [{'name':'a','parameters':{'type':'string'}}],      # 参数不是对象
        [{'name':'a','timeout':999}],                       # 超时太长
        'page_title',                                       # 不是数组
    ]:
        with pytest.raises(ClientToolError):
            validate_specs(bad,reserved={'echo'})


def _script(params:dict):
    last = params['messages'][-1]
    if last['role'] == 'tool':
        return text_reply(f'页面说：{last["content"]}')
    if last['content'] == '点一下':
        return tool_reply([('call_c','page_click',{'target':'3.1'})])
    return tool_reply([('call_t','page_title',{})])


@pytest.fixture
def client_server(make_system):
    # 换成本文件自己的脚本，再复用 test_web 的起服务逻辑
    return _script


async def _browser(base:str,session_id:str,answer,until='LoopEnd',executor=True,send:str|None='看看标题')->list[dict]:
    """扮一个浏览器：带 executor=1 连事件流，收到发给自己的 ClientToolCall 就执行并送回结果。"""
    events = []
    me = None
    async with httpx.AsyncClient(timeout=20) as client:
        async with client.stream('GET',f'{base}/api/sessions/{session_id}/events'+('?executor=1' if executor else '')) as response:
            name = None
            async for line in response.aiter_lines():
                if line.startswith('event: '):
                    name = line[7:]
                elif line.startswith('data: '):
                    data = json.loads(line[6:])
                    events.append({'event':name,**data})
                    if name == 'StreamReady':
                        me = data['executor']
                        if send:
                            await client.post(f'{base}/api/sessions/{session_id}/messages',json={'content':send})
                    elif name == 'ClientToolCall' and data['content']['executor'] == me and answer:
                        content,is_error = answer(data['content'])
                        r = await client.post(f'{base}/api/sessions/{session_id}/tool_results',
                                              json={'executor':me,'tool_call_id':data['content']['tool_call_id'],'content':content,'is_error':is_error})
                        events.append({'event':'_posted','status':r.status_code})
                    if name == until:
                        break
    return events


def _tool_messages(base,session_id):
    records = httpx.get(f'{base}/api/sessions/{session_id}').json()['messages']
    return [r['message'] for r in records if r['message']['role'] == 'tool']


def test_round_trip(server):
    base,system,fake = server
    fake.script = _script
    created = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS})
    assert created.status_code == 201 and created.json()['client_tools'] == ['page_click','page_title']
    session_id = created.json()['session_id']

    events = asyncio.run(_browser(base,session_id,lambda call:({'title':'工作量填报'},False)))

    call = next(e for e in events if e['event'] == 'ClientToolCall')['content']
    assert call['tool_call_name'] == 'page_title' and call['arguments'] == {}
    assert next(e for e in events if e['event'] == '_posted')['status'] == 200
    assert _tool_messages(base,session_id)[0]['content'] == '{"title": "工作量填报"}'
    # 模型看到的 tools 里有客户端工具，参数说明原样
    sent = {t['function']['name']:t for t in fake.calls[0]['tools']}
    assert sent['page_click']['function']['parameters']['required'] == ['target']


def test_client_error_and_timeout(server):
    base,system,fake = server
    fake.script = _script
    session_id = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS}).json()['session_id']
    asyncio.run(_browser(base,session_id,lambda call:('控件已变化，请重新观察',True)))
    error = json.loads(_tool_messages(base,session_id)[0]['content'])
    assert error == {'error':'client_tool_error','message':'控件已变化，请重新观察'}

    # page_click 声明了 2 秒超时；浏览器不回，2 秒后模型拿到超时回执，循环照常结束
    asyncio.run(_browser(base,session_id,answer=None,send='点一下'))
    error = json.loads(_tool_messages(base,session_id)[-1]['content'])
    assert error['error'] == 'tool_timeout' and '2' in error['message']
    session = system.sessions.get(session_id)
    assert session.client_tools.pending == {}
    # 超时摘掉的调用记在 expired 里，结果迟到时认得出来
    assert session.client_tools.expired == {'call_c':'page_click'}


def test_no_executor(server,monkeypatch):
    import session.client_tools as ct
    monkeypatch.setattr(ct,'EXECUTOR_GRACE_SECONDS',0.2)
    base,system,fake = server
    fake.script = _script
    session_id = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS}).json()['session_id']
    # 只看不执行的连接（没带 executor=1）
    asyncio.run(_browser(base,session_id,answer=lambda c:('x',False),executor=False))
    assert json.loads(_tool_messages(base,session_id)[0]['content'])['error'] == 'no_executor'


def test_only_current_executor_counts(server):
    base,system,fake = server
    session_id = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS}).json()['session_id']
    session = system.sessions.get(session_id)
    old = session.client_tools.attach_executor()
    new = session.client_tools.attach_executor()
    assert old != new and session.client_tools.executor_id == new
    r = httpx.post(f'{base}/api/sessions/{session_id}/tool_results',json={'executor':old,'tool_call_id':'x','content':'y'})
    assert r.status_code == 409
    r = httpx.post(f'{base}/api/sessions/{session_id}/tool_results',json={'executor':new,'tool_call_id':'not-pending','content':'y'})
    assert r.status_code == 404


def test_declare_rules_and_restore(server,tmp_path):
    base,system,fake = server
    assert httpx.post(f'{base}/api/sessions',json={'client_tools':[{'name':'echo'}]}).status_code == 400
    session_id = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS}).json()['session_id']
    r = httpx.put(f'{base}/api/sessions/{session_id}/client_tools',json={'client_tools':PAGE_TOOLS[:1]})
    assert r.json()['client_tools'] == ['page_title']

    # 从盘上读回：用最后一次声明的那套
    system.sessions.sessions.pop(session_id)
    restored = system.sessions.get(session_id)
    assert list(restored.client_tools.specs) == ['page_title']


def test_agent_without_browser_tool(make_system):
    from tests.conftest import WEB_PROFILE
    from web import create_app
    from starlette.testclient import TestClient
    profile = {**WEB_PROFILE,'agent_tool_autho':{'basic_tool':True}}
    system,_ = make_system([],profile=profile)
    with TestClient(create_app(system)) as client:
        r = client.post('/api/sessions',json={'client_tools':PAGE_TOOLS})
        assert r.status_code == 403
