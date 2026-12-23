"""循环的出口和错误边界。全部用假模型流，不联网。"""
import asyncio
import json

from tests.conftest import WEB_PROFILE,drain,make_tool
from tests.fake_model import text_reply,tool_reply,broken_reply


def _roles(session)->list[str]:
    return [m['role'] for m in session.message_list]

def _event_names(events)->list[str]:
    return [e['event'] for e in events]

def _trace_lines(session)->list[dict]:
    return [json.loads(line) for line in session.trace.trace_file_path.read_text(encoding='utf-8').splitlines()]

# 协议完整性：每个 tool_call 都有对应的 tool 消息，否则下一次请求会被模型接口拒掉
def _assert_protocol_complete(messages:list):
    asked = [tc['id'] for m in messages if m['role'] == 'assistant' for tc in m.get('tool_calls') or []]
    answered = [m['tool_call_id'] for m in messages if m['role'] == 'tool']
    assert asked == answered


# 出口一：模型不调工具，本轮直接结束
def test_normal_end(make_system):
    system,fake = make_system([text_reply('你好，我在。',reasoning='对方在打招呼')])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        result = await system.loop.run_loop(session,'你好')
        return session,result,drain(sub)

    session,result,events = asyncio.run(scenario())

    assert result == '你好，我在。'
    assert _roles(session) == ['system','user','assistant']
    # 思考和正文都是切片到的，要拼回完整内容
    assert session.message_list[2] == {'role':'assistant','content':'你好，我在。','reasoning_content':'对方在打招呼'}
    assert session.round == 2 and session.busy is False

    names = _event_names(events)
    assert names[:2] == ['LoopStart','UserInput'] and names[-2:] == ['StreamEnd','LoopEnd']
    # 思考先于正文，中间有一条思考结束
    assert names.index('AssistantThinking') < names.index('AssistantThinkingStreamEnd') < names.index('AssistantContent')
    assert ''.join(e['content']['message_delta'] for e in events if e['event'] == 'AssistantContent') == '你好，我在。'
    # 同一次模型调用的增量共用一个 stream_id；这一轮的事件都标着第 1 轮
    assert {e['stream_id'] for e in events if e['event'].startswith('Assistant')} == {'web_1_1'}
    assert {e['round'] for e in events} == {1}
    assert [e['seq'] for e in events] == sorted(e['seq'] for e in events)

    # 模型看到的工具只有这个身份被授权的类别：command_tool 里的 shell 不在里面
    tool_names = [t['function']['name'] for t in fake.calls[0]['tools']]
    assert tool_names == ['echo','boom','whoami']

    trace = _trace_lines(session)
    assert [t['trace_type'] for t in trace] == ['session_start','turn_context','input','assistant_output','turn_summary']
    summary = trace[-1]['trace_detail']
    assert summary['end_reason'] == 'normal' and summary['model_calls'] == 1 and summary['tool_calls'] == 0 and summary['answer'] == result
    assert summary['first_content_ms'] is not None and trace[1]['trace_detail']['prompt_hash']
    assert trace[2]['trace_detail']['input_message'] == '你好'
    output = trace[3]
    assert output['stream_key'] == 'web_1_1' and output['loop_round'] == 1
    assert output['trace_detail']['assistant_reasoning'] == '对方在打招呼'
    assert output['trace_detail']['assistant_content'] == '你好，我在。'
    assert output['trace_detail']['assistant_usage']['total_tokens'] == 15


# 出口二：模型调了工具，执行后把结果带回去再问，直到它不再要工具
def test_tool_then_continue(make_system):
    system,fake = make_system([
        tool_reply([('call_1','echo',{'text':'查一下'})],reasoning='需要用工具'),
        text_reply('查到了：echo:查一下'),
    ])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        result = await system.loop.run_loop(session,'帮我查')
        return session,result,drain(sub)

    session,result,events = asyncio.run(scenario())

    assert result == '查到了：echo:查一下'
    assert _roles(session) == ['system','user','assistant','tool','assistant']
    # 参数是分片到的，要拼回完整 JSON
    assert session.message_list[2]['tool_calls'] == [{'id':'call_1','type':'function','function':{'name':'echo','arguments':'{"text": "查一下"}'}}]
    assert session.message_list[3] == {'role':'tool','tool_call_id':'call_1','content':'echo:查一下'}
    _assert_protocol_complete(session.message_list)

    # 第二次调用时模型看到了工具结果，末尾附着用量行（上限 2 回，见 conftest），并且仍然带着工具
    assert len(fake.calls) == 2
    seen = fake.calls[1]['messages'][-1]['content']
    assert seen.startswith('echo:查一下\n\n[本轮已用工具 1/2 回，已用时 ')
    assert '秒]' in seen
    assert 'tools' in fake.calls[1]

    states = [e['content']['tool_call_state'] for e in events if e['event'] == 'AssistantToolCallUpdate']
    assert states == ['waiting','processing','success']
    # 两次模型调用是两条不同的流
    assert [e['stream_id'] for e in events if e['event'] == 'StreamEnd'] == ['web_1_1','web_1_2']

    tool_trace = [t for t in _trace_lines(session) if t['trace_type'] == 'tool_call']
    assert len(tool_trace) == 1
    detail = tool_trace[0]['trace_detail']
    assert detail['tool_call_name'] == 'echo' and detail['tool_call_state'] == 'success'
    assert detail['tool_call_args'] == '{"text": "查一下"}' and detail['tool_call_return'] == 'echo:查一下'
    assert detail['duration_ms'] >= detail['tool_func_ms'] >= 0


# 出口三：到工具次数上限，最后那批调用不执行，不带工具再调一次让模型用文字收尾
def test_tool_limit_forces_final_reply(make_system):
    executed = []
    tool = make_tool()

    @tool.tool_register(tool_name='count',tool_desc='记一次执行',tool_autho='basic_tool')
    def count(n:int)->str:
        executed.append(n)
        return f'第{n}次'

    # 身份的上限是 2 回；模型连着要了 3 回
    system,fake = make_system([
        tool_reply([('c1','count',{'n':1})]),
        tool_reply([('c2','count',{'n':2})]),
        tool_reply([('c3','count',{'n':3})]),
        text_reply('只查了两次，剩下的没查完。'),
    ],tool=tool)

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        result = await system.loop.run_loop(session,'一直查')
        return session,result,drain(sub)

    session,result,events = asyncio.run(scenario())

    assert result == '只查了两次，剩下的没查完。'
    # 第三回没有执行
    assert executed == [1,2]
    # 收尾那次请求里根本没有 tools：模型不是被劝住的，是没有工具可调
    assert len(fake.calls) == 4
    assert all('tools' in call for call in fake.calls[:3])
    assert 'tools' not in fake.calls[3] and 'tool_choice' not in fake.calls[3]

    # 没执行的那次调用也有回执，历史没有被改写，协议完整
    assert _roles(session) == ['system','user','assistant','tool','assistant','tool','assistant','tool','assistant']
    _assert_protocol_complete(session.message_list)
    refused = json.loads(session.message_list[7]['content'])
    assert refused['error'] == 'tool_budget_exhausted'
    # 程序的话没有冒充用户：整段对话里 user 消息只有用户说的那一条
    assert [m['content'] for m in session.message_list if m['role'] == 'user'] == ['一直查']

    assert [e['content']['code'] for e in events if e['event'] == 'SystemError'] == ['tool_limit_reached']
    assert _event_names(events)[-1] == 'LoopEnd'
    assert session.round == 2 and session.busy is False


# 刚好用满上限、模型自己收了尾：不算超限，不多调那一次
def test_tool_limit_not_triggered_when_model_stops(make_system):
    system,fake = make_system([
        tool_reply([('c1','echo',{'text':'a'})]),
        tool_reply([('c2','echo',{'text':'b'})]),
        text_reply('两次就够了'),
    ])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        return await system.loop.run_loop(session,'查两次'),drain(sub)

    result,events = asyncio.run(scenario())
    assert result == '两次就够了'
    assert len(fake.calls) == 3
    assert 'SystemError' not in _event_names(events)


# 工具失败：异常、参数不是 JSON、工具不存在、没授权的工具，都收成结构化回执回给模型，循环照常往下走
def test_tool_failures_become_receipts(make_system):
    system,fake = make_system([
        tool_reply([
            ('c1','boom',{}),
            ('c2','echo','{"text": 坏掉的JSON'),
            ('c3','no_such_tool',{}),
            ('c4','shell',{'command':'rm -rf /'}),
            ('c5','echo',{'wrong_name':'x'}),
            ('c6','echo',{'text':'还能用'}),
        ]),
        text_reply('有几个失败了'),
    ])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        result = await system.loop.run_loop(session,'都试试')
        return session,result,drain(sub)

    session,result,events = asyncio.run(scenario())

    assert result == '有几个失败了'
    _assert_protocol_complete(session.message_list)
    receipts = [m['content'] for m in session.message_list if m['role'] == 'tool']

    boom = json.loads(receipts[0])
    assert boom['error'] == 'tool_execution_error' and 'ValueError' in boom['message'] and '炸了' in boom['message']
    assert json.loads(receipts[1])['error'] == 'invalid_tool_arguments'
    assert json.loads(receipts[2])['error'] == 'tool_not_found'
    # 没授权的工具和不存在的工具回的是同一种回执，函数本体没有被执行
    assert json.loads(receipts[3])['error'] == 'tool_not_found'
    assert 'should never run' not in receipts[3]
    # 参数名给错：Python 的 TypeError 原样告诉模型，它能据此改
    assert json.loads(receipts[4])['error'] == 'tool_execution_error'
    # 同一批里前面的失败不影响后面的执行
    assert receipts[5] == 'echo:还能用'

    # 模型第二次调用时看到了全部六条回执
    assert [m['role'] for m in fake.calls[1]['messages'][-6:]] == ['tool']*6

    final_states = {}
    for e in events:
        if e['event'] == 'AssistantToolCallUpdate':
            final_states[e['content']['tool_call_id']] = e['content']['tool_call_state']
    assert final_states == {'c1':'error','c2':'error','c3':'error','c4':'error','c5':'error','c6':'success'}

    trace_states = [t['trace_detail']['tool_call_state'] for t in _trace_lines(session) if t['trace_type'] == 'tool_call']
    assert trace_states == ['error','error','error','error','error','success']
    # 畸形参数原样留在 trace 里
    assert [t for t in _trace_lines(session) if t['trace_type'] == 'tool_call'][1]['trace_detail']['tool_call_args'] == '{"text": 坏掉的JSON'


# 模型接口建连就失败：翻译成一条系统错误事件，不炸穿；对话里不留下没人回答的用户消息，下一轮照常
def test_model_api_error_is_contained(make_system):
    system,fake = make_system([
        RuntimeError('503 Service Unavailable'),
        text_reply('这次好了'),
    ])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        first = await system.loop.run_loop(session,'第一次')
        first_events = drain(sub)
        roles_after_error = _roles(session)
        second = await system.loop.run_loop(session,'第二次')
        return session,first,first_events,roles_after_error,second

    session,first,first_events,roles_after_error,second = asyncio.run(scenario())

    assert first.startswith('[系统错误]') and '503' in first
    errors = [e for e in first_events if e['event'] == 'SystemError']
    assert len(errors) == 1 and errors[0]['content']['code'] == 'model_api_error'
    # 出错也有 StreamEnd 和 LoopEnd：显示端不会有悬着的流，也知道这一轮结束了
    assert _event_names(first_events)[-3:] == ['StreamEnd','SystemError','LoopEnd']
    assert roles_after_error == ['system']

    assert second == '这次好了'
    assert _roles(session) == ['system','user','assistant']
    assert session.message_list[1]['content'] == '第二次'
    assert session.round == 3

    assert [t['trace_type'] for t in _trace_lines(session)] == ['session_start','turn_context','input','model_error','turn_summary','turn_context','input','assistant_output','turn_summary']


# 流到一半断掉（已经执行过工具之后）：同样收成系统错误；已经发生的工具调用和结果留在对话里，下一轮能接着聊
def test_stream_broken_midway(make_system):
    system,fake = make_system([
        tool_reply([('c1','echo',{'text':'a'})]),
        broken_reply('说到一半'),
        text_reply('接上了'),
    ])

    async def scenario():
        session = await system.sessions.create('web')
        first = await system.loop.run_loop(session,'查')
        second = await system.loop.run_loop(session,'继续')
        return session,first,second

    session,first,second = asyncio.run(scenario())

    assert first.startswith('[系统错误]')
    assert second == '接上了'
    assert _roles(session) == ['system','user','assistant','tool','user','assistant']
    _assert_protocol_complete(session.message_list)
    # 断流前收到的半句留在 trace 里当证据，但不进对话
    model_error = [t for t in _trace_lines(session) if t['trace_type'] == 'model_error'][0]
    assert model_error['trace_detail']['assistant_content'] == '说到一半'


# 上一轮断在「模型要了工具、结果没写回」的位置：开新一轮前补上回执，否则模型接口会拒掉这段历史
def test_dangling_tool_calls_are_closed(make_system):
    system,fake = make_system([text_reply('好的')])

    async def scenario():
        session = await system.sessions.create('web')
        session.message_insert({'role':'user','content':'上一轮的问题'},source='user')
        session.message_insert({'role':'assistant','content':None,'tool_calls':[
            {'id':'old_1','type':'function','function':{'name':'echo','arguments':'{"text":"a"}'}},
            {'id':'old_2','type':'function','function':{'name':'echo','arguments':'{"text":"b"}'}},
        ]},source='web')
        session.message_insert({'role':'tool','tool_call_id':'old_1','content':'echo:a'},source='tool')
        await system.loop.run_loop(session,'新问题')
        return session

    session = asyncio.run(scenario())

    _assert_protocol_complete(fake.calls[0]['messages'])
    assert _roles(session) == ['system','user','assistant','tool','tool','user','assistant']
    assert json.loads(session.message_list[4]['content'])['error'] == 'tool_interrupted'


# 引擎自己的故障（这里用落盘失败模拟）：这场对话报错收场，不抛到外面
def test_internal_error_is_contained(make_system):
    system,fake = make_system([text_reply('写不进去')])

    async def scenario():
        session = await system.sessions.create('web')
        sub = session.channel.subscribe()
        def broken_insert(message,source):
            raise OSError('磁盘满了')
        session.message_insert = broken_insert
        result = await system.loop.run_loop(session,'你好')
        return session,result,drain(sub)

    session,result,events = asyncio.run(scenario())

    assert result.startswith('[系统错误]') and '磁盘满了' in result
    assert [e['content']['code'] for e in events if e['event'] == 'SystemError'] == ['internal_error']
    assert _event_names(events)[-1] == 'LoopEnd' and session.busy is False
    assert 'loop_error' in [t['trace_type'] for t in _trace_lines(session)]


# 身份的 max_toolcalls 没写时用全局默认值
def test_max_toolcalls_default(make_system):
    from config import MAX_TOOLCALLS
    profile = {k:v for k,v in WEB_PROFILE.items() if k != 'max_toolcalls'}
    system,fake = make_system([],profile=profile)
    assert system.agents['web'].max_toolcalls == MAX_TOOLCALLS


# 渠道相关的请求附加项来自配置：额外参数原样带上；配了会话请求头就把对话编号填进去
def test_model_request_extras(make_system):
    system,fake = make_system([text_reply('好'),text_reply('好')])
    agent = system.agents['web']
    agent.model_params = {'reasoning_effort':'high','extra_body':{'thinking':{'type':'enabled'}}}
    agent.model_session_header = 'x-session'

    async def scenario():
        a = await system.sessions.create('web')
        b = await system.sessions.create('web')
        await system.loop.run_loop(a,'你好')
        await system.loop.run_loop(b,'你好')
        return a,b

    a,b = asyncio.run(scenario())
    assert fake.calls[0]['reasoning_effort'] == 'high'
    assert fake.calls[0]['extra_body'] == {'thinking':{'type':'enabled'}}
    assert fake.calls[0]['model'] == agent.model_name and fake.calls[0]['stream'] is True
    # 每场对话带的是自己的编号
    assert fake.calls[0]['extra_headers'] == {'x-session':a.session_id}
    assert fake.calls[1]['extra_headers'] == {'x-session':b.session_id}
