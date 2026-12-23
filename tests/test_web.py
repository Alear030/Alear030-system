"""网页出口：真的起一个 HTTP 服务（假模型），用 HTTP 客户端走完整条路。"""
import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from web import create_app

from tests.fake_model import text_reply,tool_reply


def _script(params:dict):
    last = params['messages'][-1]
    if last['role'] == 'tool':
        # 引擎会在最后一条工具结果后附用量行，这里只取工具原样返回的部分
        return text_reply(f'工具说：{last["content"].split(chr(10)*2+"[本轮已用")[0]}')
    if last['content'].startswith('用工具'):
        return tool_reply([('call_1','echo',{'text':last['content']})],reasoning='要用工具')
    seen = [m['content'] for m in params['messages'] if m['role'] == 'user']
    return text_reply('听到：'+'|'.join(seen))


# 在后台线程里起一个真的 uvicorn，测试结束时关掉
@pytest.fixture
def server(make_system):
    system,fake = make_system(_script)

    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0))
        port = probe.getsockname()[1]

    uv_server = uvicorn.Server(uvicorn.Config(create_app(system),host='127.0.0.1',port=port,log_level='warning',timeout_graceful_shutdown=1))
    thread = threading.Thread(target=uv_server.run,daemon=True)
    thread.start()
    deadline = time.time()+10
    while not uv_server.started:
        assert time.time() < deadline,'服务没起来'
        time.sleep(0.02)

    yield f'http://127.0.0.1:{port}',system,fake

    uv_server.should_exit = True
    thread.join(timeout=10)


# 读一条事件流，直到收到 until 这个事件（含）为止
async def _read_events(client:httpx.AsyncClient,url:str,until:str='LoopEnd',on_ready=None,headers:dict|None=None)->list[dict]:
    events = []
    async with client.stream('GET',url,headers=headers) as response:
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('text/event-stream')
        name = None
        async for line in response.aiter_lines():
            if line.startswith('event: '):
                name = line[7:]
            elif line.startswith('data: '):
                data = json.loads(line[6:])
                if name == 'StreamReady':
                    if on_ready:
                        await on_ready(data)
                else:
                    events.append(data)
                if name == until:
                    break
    return events


def test_full_conversation_over_http(server):
    base,system,fake = server

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            created = await client.post('/api/sessions',json={})
            assert created.status_code == 201
            sid = created.json()['session_id']
            assert created.json()['agent_name'] == 'web'

            async def turn(text:str)->list[dict]:
                # 先接上事件流，收到 StreamReady 再发消息，这一轮的事件一条都不会漏
                async def send(ready):
                    posted = await client.post(f'/api/sessions/{sid}/messages',json={'content':text})
                    assert posted.status_code == 202
                return await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)

            first = await turn('我叫小明')
            second = await turn('用工具查一下')
            third = await turn('我叫什么')
            record = (await client.get(f'/api/sessions/{sid}')).json()
            return sid,first,second,third,record

    sid,first,second,third,record = asyncio.run(scenario())

    def text_of(events):
        return ''.join(e['content']['message_delta'] for e in events if e['event'] == 'AssistantContent')

    assert [e['event'] for e in first][:2] == ['LoopStart','UserInput']
    assert text_of(first) == '听到：我叫小明'
    # 工具调用过程在事件流里看得到：等待 → 执行中 → 完成，带参数和结果
    tool_events = [e['content'] for e in second if e['event'] == 'AssistantToolCallUpdate']
    assert [t['tool_call_state'] for t in tool_events] == ['waiting','processing','success']
    assert json.loads(tool_events[0]['tool_call_args']) == {'text':'用工具查一下'}
    assert tool_events[2]['tool_call_return'] == 'echo:用工具查一下'
    assert any(e['event'] == 'AssistantThinking' for e in second)
    assert text_of(second) == '工具说：echo:用工具查一下'
    # 第三轮记得前两轮
    assert text_of(third) == '听到：我叫小明|用工具查一下|我叫什么'
    assert {e['session_id'] for e in first+second+third} == {sid}

    # 对话记录接口：给显示端恢复历史用，不带系统提示
    assert record['busy'] is False and record['round'] == 4
    assert [m['message']['role'] for m in record['messages']] == ['user','assistant','user','assistant','tool','assistant','user','assistant']
    assert [m['round'] for m in record['messages']] == [1,1,2,2,2,2,3,3]


# 两个浏览器各开一场对话，同时发消息，互不影响
def test_two_sessions_over_http(server):
    base,system,fake = server

    async def one(client,name:str):
        sid = (await client.post('/api/sessions',json={})).json()['session_id']
        texts = []
        for sentence in (f'{name}一',f'{name}二'):
            async def send(ready):
                await client.post(f'/api/sessions/{sid}/messages',json={'content':sentence})
            events = await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)
            assert {e['session_id'] for e in events} == {sid}
            texts.append(''.join(e['content']['message_delta'] for e in events if e['event'] == 'AssistantContent'))
        return sid,texts

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            return await asyncio.gather(one(client,'甲'),one(client,'乙'))

    (sid_a,texts_a),(sid_b,texts_b) = asyncio.run(scenario())
    assert sid_a != sid_b
    assert texts_a == ['听到：甲一','听到：甲一|甲二']
    assert texts_b == ['听到：乙一','听到：乙一|乙二']


# 断线重连：带着上次收到的序号回来，漏掉的事件补发
def test_event_stream_resume(server):
    base,system,fake = server

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            sid = (await client.post('/api/sessions',json={})).json()['session_id']

            async def send(ready):
                await client.post(f'/api/sessions/{sid}/messages',json={'content':'你好'})
            full = await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)

            # 这一轮已经结束，没有新事件了；带着序号重连，应当把那之后的事件补回来
            cut = full[2]['seq']
            by_header = await _read_events(client,f'/api/sessions/{sid}/events',headers={'Last-Event-ID':str(cut)})
            by_query = await _read_events(client,f'/api/sessions/{sid}/events?after={cut}')
            return full,cut,by_header,by_query

    full,cut,by_header,by_query = asyncio.run(scenario())
    expected = [e for e in full if e['seq'] > cut]
    assert expected and by_header == expected and by_query == expected


def test_bad_requests(server):
    base,system,fake = server

    with httpx.Client(base_url=base,timeout=10) as client:
        health = client.get('/api/health').json()
        assert health['web_agents'] == ['web']
        # 存活检查带着进程内存读数，服务器上随时能看
        assert health['memory']['rss_mb'] > 0 and health['memory']['peak_rss_mb'] >= health['memory']['rss_mb']-1
        assert client.get('/').status_code == 200 and '调试页' in client.get('/').text

        missing = '20261207_120000_aaaaaaaaaaaa'
        assert client.get(f'/api/sessions/{missing}').status_code == 404
        assert client.get(f'/api/sessions/{missing}/events').status_code == 404
        assert client.post(f'/api/sessions/{missing}/messages',json={'content':'x'}).status_code == 404
        assert client.get('/api/sessions/..%2F..%2Fconfig').status_code == 404

        # 只能用标了 agent_web 的身份开对话
        assert client.post('/api/sessions',json={'agent_name':'no_such'}).status_code == 400

        sid = client.post('/api/sessions',json={}).json()['session_id']
        assert client.post(f'/api/sessions/{sid}/messages',json={'content':'   '}).status_code == 400
        assert client.post(f'/api/sessions/{sid}/messages',content=b'not json').status_code == 400

        # 上一条还在处理时再发：拒绝，不排队
        system.sessions.get(sid).busy = True
        busy = client.post(f'/api/sessions/{sid}/messages',json={'content':'再来一条'})
        assert busy.status_code == 409 and busy.json()['error'] == 'session_busy'
