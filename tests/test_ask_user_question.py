"""用户交互工具 ask_user_question：参数校验、经浏览器执行端往返问答、取消、无执行端、等待时长不计入软上限、受限对话可见、重连续接。"""
import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

import tool.tools  # noqa: F401  触发内置工具注册
from tool import tool as global_tool
from web import create_app

from tests.conftest import WEB_PROFILE,make_tool
from tests.fake_model import text_reply,tool_reply
from tests.test_client_tools import _browser,_tool_messages
from tests.test_loop import _trace_lines


INTERACTION_PROFILE = {
    **WEB_PROFILE,
    'max_toolcalls':4,
    'agent_tool_autho':{**WEB_PROFILE['agent_tool_autho'],'interaction_tool':True},
}


def _tool_with_ask():
    t = make_tool()
    t.tool_list['ask_user_question'] = dict(global_tool.tool_list['ask_user_question'])
    return t


@pytest.fixture
def ask_server(make_system):
    system,fake = make_system(lambda params:text_reply('好'),profile=INTERACTION_PROFILE,tool=_tool_with_ask())
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0))
        port = probe.getsockname()[1]
    uv_server = uvicorn.Server(uvicorn.Config(create_app(system,shared_key=''),host='127.0.0.1',port=port,log_level='warning',timeout_graceful_shutdown=1))
    thread = threading.Thread(target=uv_server.run,daemon=True)
    thread.start()
    deadline = time.time()+10
    while not uv_server.started:
        assert time.time() < deadline,'服务没起来'
        time.sleep(0.02)
    yield f'http://127.0.0.1:{port}',system,fake
    uv_server.should_exit = True
    thread.join(timeout=10)


def _call(arguments:dict,call_id:str='c_ask')->dict:
    return {'id':call_id,'type':'function','function':{'name':'ask_user_question','arguments':json.dumps(arguments,ensure_ascii=False)}}


def test_question_validation(make_system):
    t = _tool_with_ask()
    system,_ = make_system([text_reply('好')],profile=INTERACTION_PROFILE,tool=t)

    async def scenario():
        session = await system.sessions.create('web')
        emitted = []
        session.emit = lambda event,content=None,**kw: emitted.append((event,content))
        bad_cases = [
            {},
            {'question_info':[]},
            {'question_info':'not-a-list'},
            {'question_info':['bad-item']},
            {'question_info':[{'header':'标签','options':[{'label':'A'}]}]},
            {'question_info':[{'question':'选哪一个？','options':[{'label':'A'}]}]},
            {'question_info':[{'header':'标签','question':'选哪一个？','multi-option':'yes','options':[{'label':'A'}]}]},
            {'question_info':[{'header':'标签','question':'选哪一个？','options':[]}]},
            {'question_info':[{'header':'标签','question':'选哪一个？','options':[{'label':''}]}]},
            {'question_info':[{'header':'标签','question':'选哪一个？','options':[{'label':'A','description':123}]}]},
        ]
        for args in bad_cases:
            tcr = await t.match_tool(_call(args),['interaction_tool'],session=session,agent=session.agent)
            assert tcr.tool_call_state == 'error'
            assert tcr.tool_call_error['error'].startswith('invalid_question_')
        assert not any(ev == 'ClientToolCall' for ev,_ in emitted)

    asyncio.run(scenario())


def test_round_trip_single_and_multi(ask_server):
    base,system,fake = ask_server
    single_q = [{
        'header':'方式',
        'question':'你想先看哪一块？',
        'options':[{'label':'规则','description':'看约束'},{'label':'页面','description':'看交互'}],
    }]
    multi_q = [
        {
            'header':'角色',
            'question':'按哪个角色看？',
            'options':[{'label':'提交人'},{'label':'审核人'}],
        },
        {
            'header':'重点',
            'question':'关注哪些部分？',
            'multi-option':True,
            'options':[{'label':'字段'},{'label':'校验'},{'label':'按钮'}],
        },
    ]

    def script(params:dict):
        last = params['messages'][-1]
        if last['role'] == 'tool':
            raw = last['content'].split('\n\n[本轮已用')[0]
            return text_reply(f'收到：{raw}')
        if last['content'] == '多题':
            return tool_reply([('call_m','ask_user_question',{'question_info':multi_q})])
        return tool_reply([('call_s','ask_user_question',{'question_info':single_q})])

    fake.script = script
    session_id = httpx.post(f'{base}/api/sessions',json={}).json()['session_id']

    def answer_fn(call):
        qs = call['arguments']['question_info']
        if len(qs) == 1:
            return [{**qs[0],'answer':{'options':[qs[0]['options'][0]],'user_input':None}}],False
        return [
            {**qs[0],'answer':{'options':[qs[0]['options'][1]],'user_input':None}},
            {**qs[1],'answer':{'options':[qs[1]['options'][0],qs[1]['options'][2]],'user_input':'补充说明'}},
        ],False

    events1 = asyncio.run(_browser(base,session_id,answer_fn,send='单题'))
    call1 = next(e for e in events1 if e['event'] == 'ClientToolCall')['content']
    assert call1['tool_call_name'] == 'ask_user_question'
    assert call1['arguments']['question_info'] == single_q
    msg1 = json.loads(_tool_messages(base,session_id)[0]['content'])
    assert msg1[0]['answer']['options'][0]['label'] == '规则'

    asyncio.run(_browser(base,session_id,answer_fn,send='多题'))
    msg2 = json.loads(_tool_messages(base,session_id)[1]['content'])
    assert len(msg2) == 2
    assert msg2[0]['answer']['options'][0]['label'] == '审核人'
    assert [o['label'] for o in msg2[1]['answer']['options']] == ['字段','按钮']
    assert msg2[1]['answer']['user_input'] == '补充说明'


def test_cancelled_returns_no_answer(ask_server):
    base,system,fake = ask_server
    q = [{'header':'方式','question':'选一个？','options':[{'label':'A'},{'label':'B'}]}]

    def script(params:dict):
        last = params['messages'][-1]
        if last['role'] == 'tool':
            return text_reply('好，不确认了')
        return tool_reply([('call_x','ask_user_question',{'question_info':q})])

    fake.script = script
    session_id = httpx.post(f'{base}/api/sessions',json={}).json()['session_id']

    asyncio.run(_browser(base,session_id,lambda call:({'cancelled':True},False),send='跳过'))
    err1 = json.loads(_tool_messages(base,session_id)[0]['content'])
    assert err1 == {'error':'no_answer','message':'用户未回答问题'}

    asyncio.run(_browser(base,session_id,lambda call:(None,False),send='空回执'))
    err2 = json.loads(_tool_messages(base,session_id)[1]['content'])
    assert err2 == {'error':'no_answer','message':'用户未回答问题'}


def test_no_executor(ask_server,monkeypatch):
    import session.client_tools as ct
    monkeypatch.setattr(ct,'EXECUTOR_GRACE_SECONDS',0.2)
    base,system,fake = ask_server
    q = [{'header':'方式','question':'选一个？','options':[{'label':'A'},{'label':'B'}]}]
    fake.script = lambda params: text_reply('没连上') if params['messages'][-1]['role'] == 'tool' else tool_reply([('call_n','ask_user_question',{'question_info':q})])
    session_id = httpx.post(f'{base}/api/sessions',json={}).json()['session_id']

    asyncio.run(_browser(base,session_id,answer=lambda c:([],False),executor=False,send='问一下'))
    assert json.loads(_tool_messages(base,session_id)[0]['content'])['error'] == 'no_executor'


def test_user_wait_excluded_from_turn_soft_seconds(ask_server,monkeypatch):
    import loop.loop_core as loop_core
    monkeypatch.setattr(loop_core,'TURN_SOFT_SECONDS',0.25)
    base,system,fake = ask_server
    q = [{'header':'方向','question':'先查哪边？','options':[{'label':'规则'},{'label':'页面'}]}]

    def script(params:dict):
        last = params['messages'][-1]
        if last['role'] == 'user':
            return tool_reply([('c1','ask_user_question',{'question_info':q})])
        if last.get('tool_call_id') == 'c1':
            return tool_reply([('c2','echo',{'text':'继续执行'})])
        return text_reply('完成了')

    fake.script = script
    session_id = httpx.post(f'{base}/api/sessions',json={}).json()['session_id']

    async def slow_user_browser():
        async with httpx.AsyncClient(timeout=20) as client:
            async with client.stream('GET',f'{base}/api/sessions/{session_id}/events?executor=1') as response:
                name = None
                me = None
                async for line in response.aiter_lines():
                    if line.startswith('event: '):
                        name = line[7:]
                    elif line.startswith('data: '):
                        data = json.loads(line[6:])
                        if name == 'StreamReady':
                            me = data['executor']
                            await client.post(f'{base}/api/sessions/{session_id}/messages',json={'content':'慢点答'})
                        elif name == 'ClientToolCall' and data['content']['executor'] == me:
                            await asyncio.sleep(0.35)
                            qs = data['content']['arguments']['question_info']
                            ans = [{**qs[0],'answer':{'options':[qs[0]['options'][0]],'user_input':None}}]
                            await client.post(f'{base}/api/sessions/{session_id}/tool_results',
                                              json={'executor':me,'tool_call_id':data['content']['tool_call_id'],'content':ans,'is_error':False})
                        if name == 'LoopEnd':
                            break

    asyncio.run(slow_user_browser())
    msgs = _tool_messages(base,session_id)
    assert [m['tool_call_id'] for m in msgs] == ['c1','c2']
    assert msgs[1]['content'] == 'echo:继续执行'
    session = system.sessions.get(session_id)
    summary = [t['trace_detail'] for t in _trace_lines(session) if t['trace_type'] == 'turn_summary'][-1]
    assert summary['end_reason'] == 'normal'
    assert summary['user_wait_ms'] >= 300


def test_scoped_session_allows_ask_user_question():
    assert 'ask_user_question' in {t['function']['name'] for t in global_tool.get_tools(['interaction_tool'],scoped=True)}


def test_reconnect_receives_pending_question(ask_server):
    base,system,fake = ask_server
    q = [{'header':'确认','question':'要看哪页？','options':[{'label':'列表'},{'label':'详情'}]}]
    fake.script = lambda params: text_reply('已继续') if params['messages'][-1]['role'] == 'tool' else tool_reply([('call_r','ask_user_question',{'question_info':q})])
    session_id = httpx.post(f'{base}/api/sessions',json={}).json()['session_id']

    async def scenario():
        async with httpx.AsyncClient(timeout=20) as client:
            async with client.stream('GET',f'{base}/api/sessions/{session_id}/events?executor=1') as r1:
                name = None
                async for line in r1.aiter_lines():
                    if line.startswith('event: '):
                        name = line[7:]
                    elif line.startswith('data: '):
                        if name == 'StreamReady':
                            await client.post(f'{base}/api/sessions/{session_id}/messages',json={'content':'先问'})
                        elif name == 'ClientToolCall':
                            break

            # 新执行端连接，从 StreamReady.pending_client_calls 拿到未完成的提问并提交
            async with client.stream('GET',f'{base}/api/sessions/{session_id}/events?executor=1') as r2:
                name = None
                me = None
                got_pending = []
                async for line in r2.aiter_lines():
                    if line.startswith('event: '):
                        name = line[7:]
                    elif line.startswith('data: '):
                        data = json.loads(line[6:])
                        if name == 'StreamReady':
                            me = data['executor']
                            got_pending = data.get('pending_client_calls') or []
                            for call in got_pending:
                                qs = call['arguments']['question_info']
                                ans = [{**qs[0],'answer':{'options':[qs[0]['options'][1]],'user_input':None}}]
                                await client.post(f'{base}/api/sessions/{session_id}/tool_results',
                                                  json={'executor':me,'tool_call_id':call['tool_call_id'],'content':ans,'is_error':False})
                        if name == 'LoopEnd':
                            break
                return got_pending

    pending = asyncio.run(scenario())
    assert len(pending) == 1 and pending[0]['tool_call_name'] == 'ask_user_question'
    msg = json.loads(_tool_messages(base,session_id)[0]['content'])
    assert msg[0]['answer']['options'][0]['label'] == '详情'
