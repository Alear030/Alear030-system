"""用户消息附带图片：存成文件、消息里只放引用、发给模型时换成图片本体、文件没了换成一句「已过期」。"""
import asyncio
import base64
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from session.session_image import EXPIRED_TEXT,MAX_IMAGE_BYTES,REF_PREFIX,TOOL_IMAGE_TEXT,content_text,parse_images,resolve_images,save_images,user_content
from web import create_app

from tests.fake_model import text_reply,tool_reply
from tests.test_web import _read_events

JPEG = b'\xff\xd8\xff\xe0'+b'\x00'*60
PNG = b'\x89PNG\r\n\x1a\n'+b'\x00'*60
B64 = lambda data:base64.b64encode(data).decode('ascii')


# ---------- 校验 ----------

def test_parse_images_accepts_known_kinds():
    images,problem = parse_images([{'type':'image/jpeg','data':B64(JPEG)},{'type':'image/png','data':B64(PNG)}])
    assert problem is None
    assert [mime for _,mime in images] == ['image/jpeg','image/png']
    assert parse_images(None) == ([],None)


@pytest.mark.parametrize('raw,problem',[
    ('x','images 应该是数组'),
    ([{'data':B64(JPEG)}]*4,'一条消息最多带 3 张图'),
    ([{'data':''}],'图片内容为空'),
    ([{'data':'不是base64!'}],'图片内容不是 base64'),
    ([{'data':B64(b'GIF89a'+b'\x00'*20)}],'只支持 JPEG、PNG、WEBP 图片'),
    ([{'data':B64(b'\xff\xd8\xff'+b'\x00'*MAX_IMAGE_BYTES)}],'图片太大了'),
])
def test_parse_images_rejects(raw,problem):
    assert parse_images(raw) == ([],problem)


# ---------- 引用与还原 ----------

def test_resolve_replaces_refs_and_marks_missing(tmp_path):
    refs = save_images(tmp_path,3,[(JPEG,'image/jpeg'),(PNG,'image/png')])
    assert all(ref.startswith(REF_PREFIX+'3-') for ref in refs)
    assert refs[0].endswith('.jpg') and refs[1].endswith('.png')
    messages = [{'role':'system','content':'系统'},{'role':'user','content':user_content('看图',refs)}]

    out = resolve_images(messages,tmp_path)
    parts = out[1]['content']
    assert parts[0] == {'type':'text','text':'看图'}
    assert parts[1]['image_url']['url'] == 'data:image/jpeg;base64,'+B64(JPEG)
    assert parts[2]['image_url']['url'] == 'data:image/png;base64,'+B64(PNG)
    # 原列表就是对话本身，不能被改
    assert messages[1]['content'][1]['image_url']['url'] == refs[0]

    (tmp_path/refs[0][len(REF_PREFIX):]).unlink()
    parts = resolve_images(messages,tmp_path)[1]['content']
    assert parts[1] == {'type':'text','text':EXPIRED_TEXT}
    assert parts[2]['image_url']['url'].startswith('data:image/png;base64,')


def test_resolve_refuses_paths_outside_the_folder(tmp_path):
    (tmp_path/'secret.jpg').write_bytes(JPEG)
    inner = tmp_path/'inner'
    inner.mkdir()
    messages = [{'role':'user','content':user_content('看',[REF_PREFIX+'../secret.jpg'])}]
    assert resolve_images(messages,inner)[0]['content'][1] == {'type':'text','text':EXPIRED_TEXT}


def test_plain_text_messages_pass_through(tmp_path):
    messages = [{'role':'user','content':'你好'}]
    assert resolve_images(messages,tmp_path) is messages
    assert user_content('你好',[]) == '你好'
    assert content_text(user_content('看',[REF_PREFIX+'1-1-a.jpg']*2)) == '看 [图 2 张]'


# ---------- 走一遍 HTTP ----------

# 假模型：把它收到的最后一条用户消息里有几张图、第一张是什么开头报回来
def _script(params:dict):
    user = [m for m in params['messages'] if m['role'] == 'user'][-1]
    content = user['content']
    if isinstance(content,str):
        return text_reply('文字：'+content)
    urls = [p['image_url']['url'][:30] for p in content if p['type'] == 'image_url']
    texts = [p['text'] for p in content if p['type'] == 'text']
    return text_reply(f'图{len(urls)}：'+'|'.join(urls)+'；字：'+'|'.join(texts))


@pytest.fixture
def server(make_system,tmp_path):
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
    yield f'http://127.0.0.1:{port}',system,fake,tmp_path
    uv_server.should_exit = True
    thread.join(timeout=10)


def test_image_message_over_http(server):
    base,system,fake,tmp_path = server

    async def scenario():
        async with httpx.AsyncClient(base_url=base,timeout=10) as client:
            sid = (await client.post('/api/sessions',json={})).json()['session_id']

            async def turn(body:dict)->list[dict]:
                async def send(ready):
                    posted = await client.post(f'/api/sessions/{sid}/messages',json=body)
                    assert posted.status_code == 202
                return await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)

            bad = await client.post(f'/api/sessions/{sid}/messages',json={'content':'看','images':[{'type':'image/gif','data':B64(b'GIF89a')}]})
            first = await turn({'content':'看看这张图','images':[{'type':'image/jpeg','data':B64(JPEG)}]})
            second = await turn({'content':'接着说'})
            # 第三轮之前把图删掉：模拟 30 天清理之后再接着聊
            for path in (tmp_path/'session_image'/sid).iterdir():
                path.unlink()
            third = await turn({'content':'还在吗'})
            record = (await client.get(f'/api/sessions/{sid}')).json()
            return sid,bad,first,second,third,record

    sid,bad,first,second,third,record = asyncio.run(scenario())

    def text_of(events):
        return ''.join(e['content']['message_delta'] for e in events if e['event'] == 'AssistantContent')

    assert bad.status_code == 400 and bad.json()['error'] == 'bad_image'
    assert text_of(first) == '图1：data:image/jpeg;base64,/9j/4AA；字：看看这张图'
    assert text_of(second) == '文字：接着说'
    # 第二轮的请求里，第一轮那条带图的消息仍然带着图本体：后面的追问也看得到这张图
    history = fake.calls[1]['messages']
    old = next(m for m in history if m['role'] == 'user' and isinstance(m['content'],list))
    assert old['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,')
    # 第三轮：图片文件没了，换成一句话，对话照样跑
    old = next(m for m in fake.calls[2]['messages'] if m['role'] == 'user' and isinstance(m['content'],list))
    assert old['content'][1] == {'type':'text','text':EXPIRED_TEXT}
    assert text_of(third) == '文字：还在吗'

    # 对话文件和 trace 里只有引用，没有图片本体
    session_text = (tmp_path/'session_detail'/f'{sid}.jsonl').read_text(encoding='utf-8')
    assert REF_PREFIX in session_text and B64(JPEG) not in session_text
    trace_lines = [json.loads(line) for line in (tmp_path/'trace_log'/f'{sid}.jsonl').read_text(encoding='utf-8').splitlines()]
    inputs = [r['trace_detail'] for r in trace_lines if r['trace_type'] == 'input']
    assert inputs[0]['input_images'][0].startswith(REF_PREFIX+'1-')
    assert 'input_images' not in inputs[1]
    assert B64(JPEG) not in json.dumps(trace_lines)
    # 历史接口原样给出内容块（显示端自己决定怎么画）
    assert record['messages'][0]['message']['content'][0] == {'type':'text','text':'看看这张图'}

    # 从盘上读回这场对话：带图的消息原样还原
    system.sessions.sessions.clear()
    restored = system.sessions.get(sid)
    assert restored.message_list[1]['content'][1]['image_url']['url'].startswith(REF_PREFIX)


# ---------- 浏览器工具结果带图 ----------

def test_tool_images_follow_the_whole_batch(tmp_path):
    refs = save_images(tmp_path,1,[(JPEG,'image/jpeg')])
    messages = [
        {'role':'user','content':'看看'},
        {'role':'assistant','content':'','tool_calls':[{'id':'a'},{'id':'b'}]},
        {'role':'tool','tool_call_id':'a','content':'截好了','images':refs},
        {'role':'tool','tool_call_id':'b','content':'别的'},
        {'role':'assistant','content':'看到了'},
    ]
    out = resolve_images(messages,tmp_path)
    assert [m['role'] for m in out] == ['user','assistant','tool','tool','user','assistant']
    assert all('images' not in m for m in out)
    assert out[4]['content'][0]['text'] == TOOL_IMAGE_TEXT
    assert out[4]['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,')
    assert messages[2]['images'] == refs


@pytest.mark.parametrize('image,ok',[(JPEG,True),(b'GIF89a',False)])
def test_client_tool_result_with_image_over_http(make_system,image,ok):
    def script(params):
        if params['messages'][-1]['role'] == 'user' and params['messages'][-1]['content'] == '看页面':
            return tool_reply([('c1','shot',{})])
        return text_reply('好')
    system,fake = make_system(script)
    session = asyncio.run(asyncio.wait_for(_shot_turn(system,image),15))
    tool = next(m for m in session.message_list if m['role'] == 'tool')
    last = fake.calls[-1]['messages']
    if ok:
        assert tool['content'] == '截好了' and tool['images'][0].startswith(REF_PREFIX)
        assert last[-1]['content'][1]['image_url']['url'] == 'data:image/jpeg;base64,'+B64(JPEG)
        assert B64(JPEG) not in session.session_path.read_text(encoding='utf-8')
    else:
        assert 'images' not in tool and '只支持' in tool['content']


async def _shot_turn(system,image):
    transport = httpx.ASGITransport(app=create_app(system))
    async with httpx.AsyncClient(transport=transport,base_url='http://t') as client:
        sid = (await client.post('/api/sessions',json={'client_tools':[{'name':'shot'}]})).json()['session_id']
        session = system.sessions.get(sid)
        executor = session.client_tools.attach_executor()
        await client.post(f'/api/sessions/{sid}/messages',json={'content':'看页面'})
        while not session.client_tools.pending:
            await asyncio.sleep(0.01)
        call = session.client_tools.pending_calls()[0]
        posted = await client.post(f'/api/sessions/{sid}/tool_results',json={'executor':executor,'tool_call_id':call['tool_call_id'],'content':'截好了','images':[{'data':B64(image)}]})
        assert posted.status_code == 200
        await session.turn_task
        return session
