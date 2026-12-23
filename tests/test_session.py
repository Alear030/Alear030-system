"""对话：多场并存互不串台、落盘与读回、闲置释放、事件通道。"""
import asyncio
import json

from session import Sessions,EventChannel
from session import channel_core

from tests.conftest import drain
from tests.fake_model import text_reply,tool_reply


# 一个「看请求内容决定怎么回」的假模型：回复里带着它这次请求看到的东西，
# 所以只要有一条消息串到别的对话里，回复内容就会露馅
def _echo_script(params:dict):
    last = params['messages'][-1]
    if last['role'] == 'tool':
        return text_reply(f'你的对话编号是 {last["content"]}')
    if last['content'].startswith('查编号'):
        return tool_reply([(f'call_{len(params["messages"])}','whoami',{})])
    seen = [m['content'] for m in params['messages'] if m['role'] == 'user']
    return text_reply('我听到过：'+'|'.join(seen),reasoning='回想一下')


# 两场对话在同一个进程、同一台 Loop 里同时进行，各自的消息、文件、trace、事件互不相干
def test_two_sessions_do_not_cross(make_system):
    system,fake = make_system(_echo_script)

    async def talk(session,name:str):
        sub = session.channel.subscribe()
        await system.loop.run_loop(session,f'{name}的第一句')
        await system.loop.run_loop(session,f'查编号-{name}')
        await system.loop.run_loop(session,f'{name}的第三句')
        return drain(sub)

    async def scenario():
        a = await system.sessions.create('web')
        b = await system.sessions.create('web')
        events_a,events_b = await asyncio.gather(talk(a,'甲'),talk(b,'乙'))
        return a,b,events_a,events_b

    a,b,events_a,events_b = asyncio.run(scenario())

    assert a.session_id != b.session_id
    # 假模型每个分片都让出事件循环，两场对话的模型调用确实是交错进行的（6 轮 + 2 次工具后的再调）
    assert len(fake.calls) == 8

    for session,me,other in ((a,'甲','乙'),(b,'乙','甲')):
        text = json.dumps(session.message_list,ensure_ascii=False)
        assert other not in text
        # 第三轮的回复里是这场对话自己说过的三句，说明每一轮都接着同一条消息列表
        assert session.message_list[-1]['content'] == f'我听到过：{me}的第一句|查编号-{me}|{me}的第三句'
        # 工具拿到的 runtime.session 是发起调用的那场对话
        tool_message = [m for m in session.message_list if m['role'] == 'tool'][0]
        assert tool_message['content'] == session.session_id
        assert session.round == 4

        # 落盘文件和 trace 各一份，里面只有自己的内容
        file_text = session.session_path.read_text(encoding='utf-8')
        trace_text = session.trace.trace_file_path.read_text(encoding='utf-8')
        assert me in file_text and other not in file_text
        assert me in trace_text and other not in trace_text

    assert a.session_path != b.session_path and a.trace.trace_file_path != b.trace.trace_file_path

    # 事件通道各一条：每条通道上只有自己这场对话的事件，序号各自从 1 连续往上
    for session,events,other in ((a,events_a,'乙'),(b,events_b,'甲')):
        assert {e['session_id'] for e in events} == {session.session_id}
        assert other not in json.dumps(events,ensure_ascii=False)
        assert [e['seq'] for e in events] == list(range(1,len(events)+1))
        assert [e['event'] for e in events].count('LoopEnd') == 3


# 同一场对话里连续两轮：第二轮模型看到第一轮的内容
def test_second_turn_remembers_first(make_system):
    system,fake = make_system(_echo_script)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'我叫小明')
        return await system.loop.run_loop(session,'我叫什么')

    assert asyncio.run(scenario()) == '我听到过：我叫小明|我叫什么'
    second_call_roles = [m['role'] for m in fake.calls[1]['messages']]
    assert second_call_roles == ['system','user','assistant','user']
    # 上一轮的思考内容随消息一起回传
    assert fake.calls[1]['messages'][2]['reasoning_content'] == '回想一下'


# 服务重启（或对话闲置被放掉）之后，凭编号从盘上读回来，接着聊
def test_restore_from_disk(make_system,tmp_path):
    system,fake = make_system(_echo_script)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'第一句')
        await system.loop.run_loop(session,'查编号')

        # 另起一个对话容器，等于进程重启：内存里什么都没有，只有盘上的文件
        fresh = Sessions(agents=system.agents,session_dir=tmp_path/'session_detail',trace_dir=tmp_path/'trace_log')
        restored = fresh.get(session.session_id)
        assert restored is not session
        assert restored.message_list == session.message_list
        assert restored.round == 3
        await system.loop.run_loop(restored,'重启后的一句')
        return session,restored

    session,restored = asyncio.run(scenario())

    assert restored.message_list[-1]['content'] == '我听到过：第一句|查编号|重启后的一句'
    assert restored.round == 4
    # 接着往同一个文件、同一个 trace 里写
    assert restored.session_path == session.session_path
    trace_types = [json.loads(line)['trace_type'] for line in restored.trace.trace_file_path.read_text(encoding='utf-8').splitlines()]
    assert trace_types[0] == 'session_start' and 'session_restore' in trace_types


def test_restore_tolerates_torn_last_line(make_system):
    system,fake = make_system(_echo_script)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'第一句')
        return session

    session = asyncio.run(scenario())
    # 进程被杀时最后一行只写了一半
    with open(session.session_path,'a',encoding='utf-8') as f:
        f.write('{"record":"message","round":2,"source":"user","mess')

    del system.sessions.sessions[session.session_id]
    restored = system.sessions.get(session.session_id)
    assert restored.message_list == session.message_list


# 编号不合规矩的、盘上没有的，一律取不到；尤其不能让编号被拿去拼路径
def test_get_rejects_bad_ids(make_system,tmp_path):
    system,fake = make_system([])
    (tmp_path/'secret.jsonl').write_text('{"record":"session","agent_name":"web"}\n{"record":"message","round":0,"message":{}}\n',encoding='utf-8')

    for bad in ['','../secret','..\\secret','20261207_120000_zzzzzzzzzzzz','20261207_120000_aaaaaaaaaaaa',None,123]:
        assert system.sessions.get(bad) is None


# 同一秒开很多场对话，编号不重复
def test_session_ids_are_unique(make_system):
    system,fake = make_system([])

    async def scenario():
        return [(await system.sessions.create('web')).session_id for _ in range(50)]

    ids = asyncio.run(scenario())
    assert len(set(ids)) == 50


# 闲置的对话从内存里放掉；正在跑的、有人在收事件的不动；放掉的还能凭编号读回来
def test_sweep_releases_idle_sessions(make_system):
    system,fake = make_system(_echo_script)

    async def scenario():
        idle = await system.sessions.create('web')
        busy = await system.sessions.create('web')
        watched = await system.sessions.create('web')
        await system.loop.run_loop(idle,'一句话')
        busy.busy = True
        watched.channel.subscribe()

        released = await system.sessions.sweep(idle_seconds=0)
        return idle,busy,watched,released

    idle,busy,watched,released = asyncio.run(scenario())

    assert released == 1
    assert set(system.sessions.sessions) == {busy.session_id,watched.session_id}
    assert json.loads(idle.trace.trace_file_path.read_text(encoding='utf-8').splitlines()[-1])['trace_type'] == 'trace_end'
    assert system.sessions.get(idle.session_id).message_list == idle.message_list


# 事件通道：晚来的接收端可以从某个序号之后补收；新一轮开始时清掉上一轮的缓冲
def test_channel_replay():
    channel = EventChannel()
    for i in range(5):
        channel.publish({'event':'X','content':{'i':i}})

    assert drain(channel.subscribe()) == []
    assert [e['seq'] for e in drain(channel.subscribe(after_seq=0))] == [1,2,3,4,5]
    assert [e['seq'] for e in drain(channel.subscribe(after_seq=3))] == [4,5]

    channel.reset_replay()
    channel.publish({'event':'X','content':{}})
    # 序号不因清缓冲而回头
    assert [e['seq'] for e in drain(channel.subscribe(after_seq=0))] == [6]


# 一个卡住不取的接收端不会无限积压：超过上限就被通道断开，别的接收端不受影响
def test_channel_drops_stuck_subscriber(monkeypatch):
    monkeypatch.setattr(channel_core,'EVENT_BACKLOG_LIMIT',10)
    channel = EventChannel()
    stuck = channel.subscribe()
    healthy = channel.subscribe()

    for i in range(30):
        channel.publish({'event':'X','content':{}})
        drain(healthy)

    assert stuck.overflow is True and stuck not in channel.subscribers
    assert stuck.queue.qsize() == 10
    assert healthy.overflow is False and healthy in channel.subscribers
