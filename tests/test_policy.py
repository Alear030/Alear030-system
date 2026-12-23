"""声明式权限策略层：9 级优先级、谓词与 fail-closed、ask_user 审批与浏览器往返、按身份从 YAML 装配。"""
import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from hook import Hooks
from policy import PolicyEngine,allow,allow_all,ask_user,deny,deny_all,mcp_pattern
from tests.conftest import WEB_PROFILE,make_tool
from tests.fake_model import text_reply,tool_reply
from tests.test_loop import _trace_lines
from web import create_app


def _call(name:str,arguments:dict,call_id:str='c1')->dict:
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


def test_nine_level_precedence_and_short_circuit():
    engine = PolicyEngine([
        allow_all(name='g_allow'),
        ask_user('*',name='g_ask'),
        deny_all(name='g_deny'),
        allow(mcp_pattern('om'),name='p_allow'),
        ask_user(mcp_pattern('om'),name='p_ask'),
        deny(mcp_pattern('om'),name='p_deny'),
        allow(mcp_pattern('om','read'),name='s_allow'),
        ask_user(mcp_pattern('om','update'),name='s_ask'),
        deny(mcp_pattern('om','delete'),name='s_deny'),
        # 同级先匹配者胜出
        deny(mcp_pattern('om','delete'),reason='first',name='s_deny_first'),
    ])
    # 1. 具体 deny > 其他
    r = engine.evaluate('mcp__om__delete',{})
    assert r.name == 's_deny'
    # 2. 具体 ask_user > 前缀 deny
    assert engine.evaluate('mcp__om__update',{}).name == 's_ask'
    # 3. 具体 allow > 前缀 deny
    assert engine.evaluate('mcp__om__read',{}).name == 's_allow'
    # 4. 前缀 deny > 前缀 ask_user / allow
    assert engine.evaluate('mcp__om__other',{}).name == 'p_deny'
    # 5. 前缀 ask_user > 前缀 allow
    e2 = PolicyEngine([allow('page_*',name='p_allow'),ask_user('page_*',name='p_ask'),deny_all(name='g_deny')])
    assert e2.evaluate('page_click',{}).name == 'p_ask'
    # 6. 前缀 allow > 全局 deny
    e3 = PolicyEngine([allow('page_*',name='p_allow'),deny_all(name='g_deny')])
    assert e3.evaluate('page_click',{}).name == 'p_allow'
    # 7-9. 全局 deny > ask_user > allow
    assert engine.evaluate('unknown',{}).name == 'g_deny'
    e4 = PolicyEngine([allow_all(name='g_allow'),ask_user('*',name='g_ask')])
    assert e4.evaluate('unknown',{}).name == 'g_ask'
    e5 = PolicyEngine([allow_all(name='g_allow')])
    assert e5.evaluate('unknown',{}).name == 'g_allow'


def test_when_predicate_and_fail_closed():
    def bad_pred(args):
        raise ZeroDivisionError('boom')

    engine = PolicyEngine([
        deny('run',when=lambda args:'rm' in args.get('cmd',''),reason='禁删',name='deny_rm'),
        deny('risky',when=bad_pred,reason='异常拦截',name='deny_broken'),
    ])
    assert engine.evaluate('run',{'cmd':'ls'}) is None
    assert engine.evaluate('run',{'cmd':'rm -rf /'}).name == 'deny_rm'
    # 谓词抛异常时 fail-closed：视为命中 deny
    assert engine.evaluate('risky',{}).name == 'deny_broken'


def test_ask_user_custom_handler_and_exception_fail_closed():
    calls = []

    async def allow_handler(**kw):
        calls.append(kw['tool_name'])
        return True

    async def boom_handler(**kw):
        raise RuntimeError('handler failed')

    tool = make_tool()
    hooks = Hooks()
    PolicyEngine([
        ask_user('echo',handler=allow_handler,reason='确认回声'),
        ask_user('whoami',handler=boom_handler,reason='确认身份'),
    ]).install(hooks)

    async def scenario():
        ok = await tool.match_tool(_call('echo',{'text':'hi'}),['basic_tool'],hooks=hooks)
        bad = await tool.match_tool(_call('whoami',{}),['basic_tool'],hooks=hooks)
        return ok,bad

    ok,bad = asyncio.run(scenario())
    assert ok.tool_call_state == 'success' and ok.tool_call_result['content'] == 'echo:hi'
    assert calls == ['echo']
    assert bad.tool_call_state == 'error' and bad.tool_call_error['error'] == 'tool_blocked'


def test_agent_yaml_policies_wired_via_build_system(make_system):
    profile = {
        **WEB_PROFILE,
        'policies':[
            {'action':'deny','pattern':'echo','reason':'策略禁止回声'},
        ],
    }
    system,fake = make_system([tool_reply([('c1','echo',{'text':'hi'})]),text_reply('被拦住了')],profile=profile)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'试试')
        return session

    session = asyncio.run(scenario())
    tool_msg = next(m for m in session.message_list if m['role'] == 'tool')
    assert json.loads(tool_msg['content'])['error'] == 'tool_blocked'
    assert '策略禁止回声' in tool_msg['content']


def test_browser_approval_handler_approve_reject_no_executor(make_system,monkeypatch):
    import loop.loop_core as loop_core
    import session.client_tools as ct
    monkeypatch.setattr(loop_core,'TURN_SOFT_SECONDS',0.25)
    monkeypatch.setattr(ct,'EXECUTOR_GRACE_SECONDS',0.2)

    profile = {
        **WEB_PROFILE,
        'policies':[{'action':'ask_user','pattern':'echo','reason':'需要批准回声'}],
    }
    system,fake = make_system(lambda params: text_reply('完成') if params['messages'][-1]['role'] == 'tool' else tool_reply([('c_ap','echo',{'text':'ok'})]),profile=profile)

    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0))
        port = probe.getsockname()[1]
    uv_server = uvicorn.Server(uvicorn.Config(create_app(system,shared_key=''),host='127.0.0.1',port=port,log_level='warning',timeout_graceful_shutdown=1))
    thread = threading.Thread(target=uv_server.run,daemon=True)
    thread.start()
    deadline = time.time()+10
    while not uv_server.started:
        assert time.time() < deadline
        time.sleep(0.02)

    base = f'http://127.0.0.1:{port}'
    try:
        async def run_with_choice(choice_label:str|None,wait_s:float=0.0,executor:bool=True):
            async with httpx.AsyncClient(base_url=base,timeout=20) as client:
                sid = (await client.post('/api/sessions',json={})).json()['session_id']
                url = f'/api/sessions/{sid}/events'+('?executor=1' if executor else '')
                async with client.stream('GET',url) as response:
                    name = None
                    me = None
                    async for line in response.aiter_lines():
                        if line.startswith('event: '):
                            name = line[7:]
                        elif line.startswith('data: '):
                            data = json.loads(line[6:])
                            if name == 'StreamReady':
                                me = data['executor']
                                await client.post(f'/api/sessions/{sid}/messages',json={'content':'跑回声'})
                            elif name == 'ClientToolCall' and data['content']['executor'] == me and choice_label is not None:
                                if wait_s:
                                    await asyncio.sleep(wait_s)
                                qs = data['content']['arguments']['question_info']
                                ans = [{**qs[0],'answer':{'options':[{'label':choice_label}],'user_input':None}}]
                                await client.post(f'/api/sessions/{sid}/tool_results',
                                                  json={'executor':me,'tool_call_id':data['content']['tool_call_id'],'content':ans,'is_error':False})
                            if name == 'LoopEnd':
                                break
                return sid

        # 批准（等待 0.35s > 0.25s 软上限，仍不算超时）
        sid_ok = asyncio.run(run_with_choice('允许执行',wait_s=0.35))
        s_ok = system.sessions.get(sid_ok)
        msg_ok = next(m for m in s_ok.message_list if m['role'] == 'tool')
        assert msg_ok['content'] == 'echo:ok'
        summary = [t['trace_detail'] for t in _trace_lines(s_ok) if t['trace_type'] == 'turn_summary'][-1]
        assert summary['user_wait_ms'] >= 300

        # 拒绝 → 拦截
        sid_no = asyncio.run(run_with_choice('拒绝'))
        msg_no = next(m for m in system.sessions.get(sid_no).message_list if m['role'] == 'tool')
        assert json.loads(msg_no['content'])['error'] == 'tool_blocked'

        # 无执行端 → fail-closed 拦截
        sid_off = asyncio.run(run_with_choice(None,executor=False))
        msg_off = next(m for m in system.sessions.get(sid_off).message_list if m['role'] == 'tool')
        assert json.loads(msg_off['content'])['error'] == 'tool_blocked'
    finally:
        uv_server.should_exit = True
        thread.join(timeout=10)
