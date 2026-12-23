"""请假系统。一个进程做四件事：网页、业务接口、给内核用的 MCP 服务、登录之后的转发层。

内核不认识用户。这里的做法：转发时把当前登录人写进 X-Share-Scope，内核把它记在对话上，
之后每次调工具都放在 MCP 请求的 _meta.scope 里带回来。它不在工具参数里，模型看不见也改不了。
"""
import os
import re
import secrets
from pathlib import Path

import httpx
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse

from store import RULES, USERS, Denied, Store

ENGINE = os.environ.get('LEAVE_ENGINE', 'http://127.0.0.1:8131')
ENGINE_KEY = os.environ['LEAVE_ENGINE_KEY']
MCP_TOKEN = os.environ['LEAVE_MCP_TOKEN']
PORT = int(os.environ.get('LEAVE_PORT', 8791))

store = Store()
logins = {}  # 登录 cookie → 用户
mcp = FastMCP('leave', host='127.0.0.1', port=PORT, stateless_http=True, json_response=True)


# ---------- 1. 给模型用的业务工具：只读 ----------

def current_user(ctx: Context):
    meta = ctx.request_context.meta
    user = (meta.model_extra or {}).get('scope') if meta else None
    if user not in USERS:
        raise Denied('没有登录信息')
    return user


@mcp.tool(description='列出当前使用者看得到的请假单。员工看到自己的，主管还能看到下属的。status 不填就是全部。')
def list_requests(ctx: Context, status: str | None = None) -> list[dict]:
    return store.list(current_user(ctx), status)


@mcp.tool(description='按单号读一张请假单的完整内容。')
def read_request(ctx: Context, id: int) -> dict:
    return store.get(current_user(ctx), id)


@mcp.tool(description='读请假制度原文。')
def read_rules(ctx: Context) -> str:
    current_user(ctx)
    return RULES


# 开对话时内核来取的说明，进系统提示。写清楚这里是什么、有什么，不写「用户说什么就做什么」
@mcp.prompt(name='scoped_instructions')
def scoped_instructions(scope: str) -> str:
    user = USERS.get(scope)
    if not user:
        raise Denied('没有登录信息')
    return f"""这里是请假系统。当前使用者：{user['name']}（{user['role']}）。
单子的状态有：待审批、已通过、已退回。制度原文用 read_rules 读。
网页上能打开单子、把退回原因填进输入框。通过和退回由使用者自己点按钮，你没有代替提交的工具。
说到某张单子时带上单号。"""


# ---------- 2. 网页和业务接口 ----------

def login_of(req: Request):
    return logins.get(req.cookies.get('leave_login'))


@mcp.custom_route('/', methods=['GET'])
async def page(req):
    return FileResponse(Path(__file__).with_name('index.html'), headers={'Cache-Control': 'no-store'})


# 示例的登录只是选一个人。真系统换成自己的登录
@mcp.custom_route('/api/login', methods=['POST'])
async def login(req):
    user = (await req.json()).get('user')
    if user not in USERS:
        return JSONResponse({'message': '没有这个人'}, 400)
    token = secrets.token_urlsafe(24)
    logins[token] = user
    res = JSONResponse(USERS[user])
    res.set_cookie('leave_login', token, httponly=True, samesite='strict')
    return res


@mcp.custom_route('/api/requests', methods=['GET'])
async def requests(req):
    user = login_of(req)
    if not user:
        return JSONResponse({'message': '请先登录'}, 401)
    return JSONResponse({'me': USERS[user], 'rows': store.list(user)})


@mcp.custom_route('/api/requests/{id:int}/decide', methods=['POST'])
async def decide(req):
    user, body = login_of(req), await req.json()
    if not user:
        return JSONResponse({'message': '请先登录'}, 401)
    try:
        return JSONResponse(store.decide(user, req.path_params['id'], body.get('ok') is True, str(body.get('reason') or '')))
    except (Denied, ValueError) as e:
        return JSONResponse({'message': str(e)}, 400)


# ---------- 3. 转发层：登录之后才碰得到内核 ----------

ALLOWED = re.compile(r'^sessions(/[\w-]{1,80}(/(messages|events|tool_results|cancel))?)?$')
client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=None), trust_env=False)


@mcp.custom_route('/api/agent/{path:path}', methods=['GET', 'POST'])
async def agent(req):
    user, path = login_of(req), req.path_params['path']
    if not user:
        return JSONResponse({'message': '请先登录'}, 401)
    if not ALLOWED.match(path):
        return JSONResponse({'message': '没有这个接口'}, 404)
    if req.method == 'POST' and req.headers.get('origin') not in (None, f"{req.url.scheme}://{req.url.netloc}"):
        return JSONResponse({'message': '来源不对'}, 403)
    # 只带内核需要的头。口令和登录人由服务端写，浏览器自己带来的同名头不会过去
    headers = {'X-Engine-Key': ENGINE_KEY, 'X-Share-Scope': user, 'Content-Type': 'application/json'}
    if req.headers.get('last-event-id'):
        headers['Last-Event-ID'] = req.headers['last-event-id']
    out = client.build_request(req.method, f'{ENGINE}/api/{path}', params=req.query_params, headers=headers, content=await req.body())
    try:
        res = await client.send(out, stream=True)
    except httpx.HTTPError:
        return JSONResponse({'message': '助手暂时连不上'}, 502)

    async def body():
        try:
            async for chunk in res.aiter_bytes():
                yield chunk
        finally:
            await res.aclose()
    return StreamingResponse(body(), res.status_code, headers={'Content-Type': res.headers.get('content-type', 'application/json'), 'Cache-Control': 'no-store'})


# ---------- 4. MCP 只对内核开放 ----------

class McpGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and scope['path'].startswith('/mcp'):
            got = dict(scope['headers']).get(b'authorization', b'')
            if not secrets.compare_digest(got, f'Bearer {MCP_TOKEN}'.encode()):
                return await JSONResponse({'message': '口令不对'}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


def build():
    app = mcp.streamable_http_app()
    app.add_middleware(McpGuard)
    return app


if __name__ == '__main__':
    uvicorn.run(build(), host='127.0.0.1', port=PORT, log_level='warning', timeout_graceful_shutdown=2)
