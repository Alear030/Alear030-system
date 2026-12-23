"""共享口令门：配了口令只认带对口令的请求，事件流照常能流。"""
from starlette.testclient import TestClient

from web import create_app

from tests.fake_model import text_reply


def _app(make_system,key):
    system,_ = make_system(lambda params:text_reply('好'))
    return create_app(system,shared_key=key)


def test_no_key_configured_lets_everything_through(make_system):
    with TestClient(_app(make_system,'')) as client:
        assert client.get('/api/health').status_code == 200


def test_missing_or_wrong_key_is_rejected(make_system):
    with TestClient(_app(make_system,'s3cret')) as client:
        for headers in ({},{'X-Engine-Key':'wrong'},{'X-Engine-Key':''}):
            r = client.get('/api/health',headers=headers)
            assert r.status_code == 401
            assert r.json()['error'] == 'unauthorized'
        assert client.post('/api/sessions',json={}).status_code == 401
        assert client.get('/').status_code == 401


def test_right_key_works_end_to_end(make_system):
    """真起一个 uvicorn：带口令能开对话、发消息、把事件流读到这一轮结束（中间件没把 SSE 憋住）。"""
    import asyncio,socket,threading,time

    import httpx,uvicorn

    from tests.test_web import _read_events

    app = _app(make_system,'s3cret')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0))
        port = probe.getsockname()[1]
    uv = uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning',timeout_graceful_shutdown=1))
    thread = threading.Thread(target=uv.run,daemon=True)
    thread.start()
    deadline = time.time()+10
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)

    async def scenario():
        headers = {'X-Engine-Key':'s3cret'}
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}',timeout=10,headers=headers) as client:
            created = await client.post('/api/sessions',json={})
            assert created.status_code == 201
            sid = created.json()['session_id']

            async def send(_ready):
                r = await client.post(f'/api/sessions/{sid}/messages',json={'content':'你好'})
                assert r.status_code == 202

            events = await _read_events(client,f'/api/sessions/{sid}/events',on_ready=send)
            text = ''.join(e['content']['message_delta'] for e in events if e['event'] == 'AssistantContent')
            assert text == '好'
    try:
        asyncio.run(scenario())
    finally:
        uv.should_exit = True
        thread.join(5)
