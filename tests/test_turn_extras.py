"""一轮的附加能力：只读工具并行、时间软上限、停止、每轮汇总记录、反馈与迟到结果进 trace。"""
import asyncio
import json
import time

import httpx

from tests.conftest import make_tool
from tests.fake_model import text_reply,tool_reply
from tests.test_loop import _roles,_trace_lines
from tests.test_web import server,_read_events  # noqa: F401  （server 是 fixture）


def _slow_tool():
    tool = make_tool()

    @tool.tool_register(tool_name='nap',tool_desc='睡一会儿',tool_autho='basic_tool')
    async def nap(seconds:float)->str:
        await asyncio.sleep(seconds)
        return f'睡了 {seconds}'

    return tool


# 同一批里的两个查资料工具一起跑：总耗时接近一个，不是两个相加；结果按原顺序写回
def test_tools_in_one_batch_run_together(make_system):
    system,fake = make_system([
        tool_reply([('c1','nap',{'seconds':0.4}),('c2','nap',{'seconds':0.4})]),
        text_reply('好了'),
    ],tool=_slow_tool())

    async def scenario():
        session = await system.sessions.create('web')
        start = time.perf_counter()
        await system.loop.run_loop(session,'睡两次')
        return session,time.perf_counter()-start

    session,elapsed = asyncio.run(scenario())
    assert elapsed < 0.75
    assert [m.get('tool_call_id') for m in session.message_list if m['role'] == 'tool'] == ['c1','c2']
    summary = _trace_lines(session)[-1]['trace_detail']
    assert summary['tool_calls'] == 2 and summary['model_calls'] == 2 and summary['tools'] == ['nap','nap']


# 一轮超过时间软上限：不再执行新的工具，不带工具再调一次让模型收尾
def test_turn_time_limit(make_system,monkeypatch):
    import loop.loop_core as loop_core
    monkeypatch.setattr(loop_core,'TURN_SOFT_SECONDS',0.2)
    system,fake = make_system([
        tool_reply([('c1','nap',{'seconds':0.3})]),
        tool_reply([('c2','echo',{'text':'不该执行'})]),
        text_reply('按已有的说'),
    ],tool=_slow_tool())

    async def scenario():
        session = await system.sessions.create('web')
        result = await system.loop.run_loop(session,'慢慢来')
        return session,result

    session,result = asyncio.run(scenario())
    assert result == '按已有的说'
    receipts = [json.loads(m['content']) for m in session.message_list if m['role'] == 'tool' and m['tool_call_id'] == 'c2']
    assert receipts[0]['error'] == 'turn_time_exhausted'
    assert 'tools' not in fake.calls[-1]
    assert _trace_lines(session)[-1]['trace_detail']['end_reason'] == 'time_limit'


# 停止：正在跑的一轮被取消，事件流收到 SystemError(cancelled) 和 LoopEnd，trace 记 cancelled，下一轮照常
def test_cancel_turn_over_http(server):
    base,system,fake = server
    fake.script = lambda params: tool_reply([('c1','nap',{'seconds':5})]) if params['messages'][-1]['role'] == 'user' and params['messages'][-1]['content'] == '睡' else text_reply('醒着')
    system.loop.tool = _slow_tool()

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            sid = (await client.post('/api/sessions',json={})).json()['session_id']

            async def send(ready):
                await client.post(f'/api/sessions/{sid}/messages',json={'content':'睡','client':{'page':'/osce/prd/x/','entry':'prd','device':'desktop','bad':{'x':1}}})
                await asyncio.sleep(0.5)
                cancelled = await client.post(f'/api/sessions/{sid}/cancel')
                assert cancelled.json() == {'ok':True,'cancelled':True}
            events = await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)

            async def again(ready):
                await client.post(f'/api/sessions/{sid}/messages',json={'content':'还在吗','client':{'where':'PRD「无人执考」'}})
            later = await _read_events(client,f'/api/sessions/{sid}/events',on_ready=again)
            fb = await client.post(f'/api/sessions/{sid}/feedback',json={'round':2,'rating':'down','reason':'太慢'})
            bad = await client.post(f'/api/sessions/{sid}/feedback',json={'rating':'meh'})
            late = await client.post(f'/api/sessions/{sid}/tool_results',json={'executor':None,'tool_call_id':'gone','content':'x'})
            return sid,events,later,fb,bad,late

    sid,events,later,fb,bad,late = asyncio.run(scenario())
    errors = [e['content'] for e in events if e['event'] == 'SystemError']
    assert errors and errors[-1]['code'] == 'cancelled' and events[-1]['event'] == 'LoopEnd'
    assert ''.join(e['content'].get('message_delta','') for e in later if e['event'] == 'AssistantContent') == '醒着'
    assert fb.status_code == 200 and bad.status_code == 400 and late.status_code == 404

    session = system.sessions.get(sid)
    trace = _trace_lines(session)
    summaries = [t['trace_detail'] for t in trace if t['trace_type'] == 'turn_summary']
    assert [s['end_reason'] for s in summaries] == ['cancelled','normal']
    context = [t['trace_detail'] for t in trace if t['trace_type'] == 'turn_context'][0]
    assert context['client'] == {'page':'/osce/prd/x/','entry':'prd','device':'desktop'} and context['engine_version']
    feedback = [t for t in trace if t['trace_type'] == 'feedback'][0]
    assert feedback['loop_round'] == 2 and feedback['trace_detail']['rating'] == 'down' and feedback['trace_detail']['reason'] == '太慢'
    # 被打断的那次调用，下一轮开头补了回执，协议完整
    assert _roles(session).count('tool') == 1
    # 网页附带的所在页面跟在消息后面交给模型
    asked = [m['content'] for m in session.message_list if m['role'] == 'user'][-1]
    assert asked.startswith('还在吗') and '使用者此刻在PRD「无人执考」' in asked
