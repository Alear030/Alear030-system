import asyncio
import contextlib
import hmac
import json
import logging
import re

from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse,JSONResponse,StreamingResponse
from starlette.routing import Route

from config import WEB_CORS_ORIGINS,WEB_HEARTBEAT_SECONDS,WEB_SHARED_KEY
from session.client_tools import ClientToolError,validate_specs
from session.session_image import parse_images,save_images

from .memory_core import process_memory

logger = logging.getLogger('alear030_system.web')

DEBUG_PAGE = Path(__file__).parent/'debug.html'

KEY_HEADER = b'x-engine-key'

# 访问范围：前面的代理替受限访客转发时加的头，值是一个不透明的范围名（分享链接的项目 key）。
# 普通访客没有这个头；浏览器自己带的同名头代理会剥掉，所以引擎只信这一处。
# 开对话时带了就记在对话上，之后这场对话的每个请求都要带同一个值：不带、带别的，都当这场对话不存在
SCOPE_HEADER = 'x-share-scope'
SCOPE_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,80}$')


# 共享口令门：没配口令时什么都不做；配了就每个 HTTP 请求都要带对的 X-Engine-Key。
# 写成纯 ASGI 中间件而不是 BaseHTTPMiddleware，免得把事件流（SSE）缓冲住。
# 排在 CORS 里面一层：浏览器的跨域预检（OPTIONS）带不了自定义头，交给外层 CORS 先应答
class SharedKeyMiddleware:

    def __init__(self,app,key:str):
        self.app = app
        self.key = key.encode()

    async def __call__(self,scope,receive,send):
        if scope['type'] != 'http' or not self.key:
            return await self.app(scope,receive,send)
        given = next((v for k,v in scope.get('headers',[]) if k == KEY_HEADER),b'')
        if hmac.compare_digest(given,self.key):
            return await self.app(scope,receive,send)
        response = JSONResponse({'error':'unauthorized','message':'缺少或错误的引擎口令'},status_code=401)
        await response(scope,receive,send)


# 网页出口：把引擎接成浏览器能用的 HTTP 接口。这一层不做任何判断，只做三件事——
# 开对话、把用户的话交给循环、把这场对话的事件接成流发出去。
#
#   POST /api/sessions                    新建对话          → {session_id, agent_name}
#   GET  /api/sessions/{id}               对话记录和状态    → {busy, round, last_seq, messages}
#   POST /api/sessions/{id}/messages      发一条用户消息    → 202 {round}；回复走事件流
#   GET  /api/sessions/{id}/events        事件流（SSE）；?executor=1 表示这条连接负责执行客户端工具
#   PUT  /api/sessions/{id}/client_tools  重新声明这场对话的客户端工具（页面换了、能力变了）
#   POST /api/sessions/{id}/tool_results  浏览器送回一次客户端工具调用的结果
#   POST /api/sessions/{id}/cancel        停止正在跑的这一轮
#   POST /api/sessions/{id}/feedback      用户对某一轮回答的评价（👍/👎 和原因），只进 trace
#   GET  /api/health                      存活检查
#   GET  /                                本机调试页
#
# 发消息和收事件分成两个接口：一轮回复里的事件不只是「对这条消息的应答」，
# 以后还会有引擎主动发给浏览器的东西（交给浏览器执行的工具调用，见 docs/BROWSER_TOOLS.md），
# 所以事件流是一条挂在对话上的长连接，而不是某次发消息请求的响应体
# 浏览器报来的上下文（当前页面、入口、设备、前端版本）：只收短字符串，进 trace 不进模型
def _clean_client(raw)->dict:
    if not isinstance(raw,dict):
        return {}
    out = {}
    for key,value in list(raw.items())[:12]:
        if isinstance(key,str) and isinstance(value,(str,int,float,bool)) and len(key) <= 40:
            out[key] = str(value)[:300]
    return out


def create_app(system,shared_key:str|None=None)->Starlette:
    # shared_key 不传就用配置里的 WEB_SHARED_KEY；测试里显式传
    shared_key = WEB_SHARED_KEY if shared_key is None else shared_key

    def error(status:int,code:str,message:str)->JSONResponse:
        return JSONResponse({'error':code,'message':message},status_code=status)

    # 这个请求的访问范围：(范围或 None, 出错时的回复)。头在但格式不对按错误处理，不当作没带
    def request_scope(request:Request):
        raw = request.headers.get(SCOPE_HEADER)
        if raw is None:
            return None,None
        if not SCOPE_PATTERN.match(raw):
            return None,error(400,'bad_scope','访问范围格式不对')
        return raw,None

    # 按编号取对话，范围对不上的当作不存在：受限访客拿不到别人的对话，普通对话也不会被带范围的请求接走。
    # 回 404 而不是 403：不透露这个编号的对话存在；网页端收到 404 会自己新开一场
    def find_session(request:Request):
        session = system.sessions.get(request.path_params['session_id'])
        if not session:
            return None
        scope,problem = request_scope(request)
        if problem or scope != session.scope:
            logger.warning('scope_mismatch session=%s',session.session_id)
            return None
        return session

    async def read_json(request:Request)->dict:
        try:
            body = await request.json()
        except (json.JSONDecodeError,UnicodeDecodeError):
            return {}
        return body if isinstance(body,dict) else {}


    async def debug_page(request:Request):
        return FileResponse(DEBUG_PAGE,headers={'Cache-Control':'no-store'})


    async def health(request:Request):
        return JSONResponse({
            'ok':True,
            'sessions_in_memory':len(system.sessions.sessions),
            'sessions_busy':sum(1 for s in system.sessions.sessions.values() if s.busy),
            'web_agents':[a.agent_name for a in system.agents.agents.values() if a.agent_web],
            'memory':process_memory(),
            'mcp':system.mcp.status,
        })


    async def create_session(request:Request):
        scope,problem = request_scope(request)
        if problem:
            return problem
        body = await read_json(request)
        web_agents = [a for a in system.agents.agents.values() if a.agent_web]
        if not web_agents:
            return error(503,'no_web_agent','没有配置面向网页的身份')

        # 不指定身份就用第一个面向网页的；指定了也只能是标了 agent_web 的
        agent_name = body.get('agent_name') or web_agents[0].agent_name
        agent = system.agents.get(agent_name)
        if not agent or not agent.agent_web:
            return error(400,'agent_not_available',f'身份 {agent_name} 不存在，或不对网页开放')

        # 浏览器可以顺带声明它能执行的工具。先校验再建对话，声明不合规就不留一个半截的对话
        specs = None
        if body.get('client_tools') is not None:
            specs,problem = check_client_tools(agent,body['client_tools'])
            if problem:
                return problem

        # 受限对话的系统提示单独拼：外部服务说明换成按这个范围给的那份（不受限的目录不能进来）
        system_prompt = await system.scoped_prompt(agent,scope) if scope is not None else None
        session = await system.sessions.create(agent.agent_name,scope=scope,system_prompt=system_prompt)
        if specs:
            session.declare_client_tools(specs)
        return JSONResponse({'session_id':session.session_id,'agent_name':agent.agent_name,'client_tools':sorted(specs or [])},status_code=201)


    def check_client_tools(agent,raw):
        if 'browser_tool' not in agent.tool_autho:
            return None,error(403,'browser_tool_not_allowed',f'身份 {agent.agent_name} 不接受浏览器执行的工具')
        try:
            return validate_specs(raw,reserved=set(system.tool.tool_list)),None
        except ClientToolError as ee:
            return None,error(400,'invalid_client_tools',str(ee))


    async def put_client_tools(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')
        # 一轮进行中换工具，模型手里那份和实际能执行的会对不上
        if session.busy:
            return error(409,'session_busy','这一轮还在进行，结束后再换工具')
        specs,problem = check_client_tools(session.agent,(await read_json(request)).get('client_tools'))
        if problem:
            return problem
        session.declare_client_tools(specs)
        return JSONResponse({'session_id':session.session_id,'client_tools':sorted(specs)})


    async def post_tool_result(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')
        body = await read_json(request)
        tool_call_id = body.get('tool_call_id')
        # 只有当前执行端送来的才算数：另一个标签页、或者被顶掉的旧执行端，结果都不收
        if body.get('executor') != session.client_tools.executor_id:
            return error(409,'not_executor','这个页面不是这场对话的执行端')
        content,is_error,refs = body.get('content',''),body.get('is_error',False),[]
        # 结果里的图只在确实有人等时才落盘。图有问题也要给模型一个回执，否则它会一直等到超时
        if body.get('images') and not is_error and session.client_tools.is_pending(tool_call_id):
            images,problem = parse_images(body['images'])
            try:
                refs = save_images(session.image_dir,session.round,images)
            except OSError:
                logger.exception('save_images_error session=%s',session.session_id)
                problem = '图片没存下来'
            if problem:
                content,is_error = problem,True
        if not isinstance(tool_call_id,str) or not session.client_tools.resolve(tool_call_id,content,is_error,images=refs):
            # 超时后才送到的结果：回填不了那次调用了，留在 trace 里排查「浏览器那头到底卡了多久」；
            # 确实是这场对话超时摘掉的调用，再记下来，下一次请求时告诉模型它其实执行了
            name = session.client_tools.expired.pop(tool_call_id,None) if isinstance(tool_call_id,str) else None
            if name:
                content = body.get('content','')
                if not isinstance(content,str):
                    content = json.dumps(content,ensure_ascii=False,default=str)
                state = '报错' if body.get('is_error') else '完成'
                session.late_client_results.append(f'{name}（{tool_call_id}）超时之后浏览器才回报{state}：{content[:300]}')
            session.trace.trace_record(trace_type='client_tool_late',source='client',loop_round=session.round,trace_detail={
                'tool_call_id':str(tool_call_id)[:80],
                'content':json.dumps(body.get('content',''),ensure_ascii=False,default=str)[:1000],
            })
            return error(404,'tool_call_not_pending','没有在等这个调用的结果（可能已超时）')
        return JSONResponse({'ok':True})


    async def get_session(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')
        return JSONResponse({
            'session_id':session.session_id,
            'agent_name':session.agent.agent_name,
            'busy':session.busy,
            'round':session.round,
            'last_seq':session.channel.seq,
            'last_stop_reason':session.last_stop_reason,
            'usage':session.budget.snapshot(),
            # 系统提示不往浏览器发
            'messages':[
                {'round':r['round'],'source':r['source'],'time':r['time'],'message':r['message']}
                for r in session.records if r['message'].get('role') != 'system'
            ],
        })


    async def post_message(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')

        body = await read_json(request)
        content = body.get('content')
        if not isinstance(content,str) or not content.strip():
            return error(400,'empty_message','消息内容不能为空')
        client = _clean_client(body.get('client'))
        images,problem = parse_images(body.get('images'))
        if problem:
            return error(400,'bad_image',problem)
        # 网页可以附上「使用者此刻在哪一页」：是这条消息的背景，原样附在消息后面给模型，引擎不解读
        if client.get('where'):
            content = f"{content}\n\n（网页附带：使用者此刻在{client['where']}）"

        # 一场对话同一时刻只跑一轮。检查和占位之间没有 await，两条同时到的消息不会都通过
        if session.busy:
            return error(409,'session_busy','上一条消息还在处理中')
        session.busy = True
        session.turn_client = client
        loop_round = session.round
        # 图片先落盘，消息里只带引用（见 session/session_image.py）
        try:
            refs = save_images(session.image_dir,loop_round,images)
        except OSError:
            session.busy = False
            logger.exception('save_images_error session=%s',session.session_id)
            return error(500,'image_save_failed','图片没存下来，再发一次试试')

        async def run():
            try:
                await system.loop.run_loop(session,content,source='user',images=refs or None)
            except Exception:
                # run_loop 自己兜住了所有异常，这里是最后一道：无论如何不能让对话卡在「还在跑」
                logger.exception('turn_task_error session=%s',session.session_id)
            finally:
                session.busy = False

        # 这一轮在后台跑，本请求立刻返回；任务挂在 session 上，免得没人引用被回收
        session.turn_task = asyncio.create_task(run())
        return JSONResponse({'session_id':session.session_id,'round':loop_round},status_code=202)


    async def cancel_turn(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')
        task = session.turn_task
        running = bool(task and not task.done())
        if running:
            task.cancel()
        return JSONResponse({'ok':True,'cancelled':running})


    async def post_feedback(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')
        body = await read_json(request)
        rating = body.get('rating')
        if rating not in ('up','down'):
            return error(400,'bad_rating','rating 只能是 up 或 down')
        loop_round = body.get('round')
        session.trace.trace_record(trace_type='feedback',source='user',loop_round=loop_round if isinstance(loop_round,int) else '',trace_detail={
            'rating':rating,
            'reason':str(body.get('reason') or '')[:40],
            'note':str(body.get('note') or '')[:500],
            'client':_clean_client(body.get('client')),
        })
        return JSONResponse({'ok':True})


    async def events(request:Request):
        session = find_session(request)
        if not session:
            return error(404,'session_not_found','对话不存在')

        # 从哪条之后开始收：浏览器自动重连时会带 Last-Event-ID；也可以用 ?after= 显式指定。
        # 都没有就只收新的
        after_raw = request.headers.get('last-event-id') or request.query_params.get('after')
        try:
            after_seq = int(after_raw) if after_raw not in (None,'') else None
        except ValueError:
            after_seq = None

        wants_executor = request.query_params.get('executor') in ('1','true')

        async def event_stream():
            sub = session.channel.subscribe(after_seq=after_seq)
            # 最后连上的执行端说了算：同一个页面断线重连、或者换了个标签页，新的接手
            executor_id = session.client_tools.attach_executor() if wants_executor else None
            try:
                # 第一条告诉浏览器「接上了」以及对话此刻的状态；它不进通道、不占序号，只发给这一条连接
                ready = {'session_id':session.session_id,'busy':session.busy,'round':session.round,'last_seq':session.channel.seq,
                         'executor':executor_id,'client_tools':sorted(session.client_tools.specs),
                         # 断线期间发出、还在等结果的调用：新执行端按 tool_call_id 去重后接着执行
                         'pending_client_calls':session.client_tools.pending_calls() if executor_id else []}
                yield f'event: StreamReady\ndata: {json.dumps(ready,ensure_ascii=False)}\n\n'

                while not sub.overflow:
                    try:
                        event = await asyncio.wait_for(sub.queue.get(),timeout=WEB_HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        # 注释行心跳：浏览器会忽略，中间的代理看到有数据就不会掐连接
                        yield ': ping\n\n'
                        continue
                    yield f'id: {event["seq"]}\nevent: {event["event"]}\ndata: {json.dumps(event,ensure_ascii=False)}\n\n'
            finally:
                session.channel.unsubscribe(sub)
                if executor_id:
                    session.client_tools.detach_executor(executor_id)

        return StreamingResponse(
            event_stream(),
            media_type='text/event-stream',
            headers={
                'Cache-Control':'no-cache',
                # 让 nginx 一类的反向代理别攒着不发
                'X-Accel-Buffering':'no',
            },
        )


    @contextlib.asynccontextmanager
    async def lifespan(app):
        # 先接好外部工具再开门：第一场对话进来时工具表就是全的
        await system.mcp.start()
        # 服务说明连上才拿得到：重拼系统提示。已开着的对话不受影响（这时还没有对话）
        for agent in system.agents.agents.values():
            agent.system_prompt = system.prompt.build_prompt(agent)
        yield
        await system.mcp.stop()
        # 退出：停掉还在跑的轮次，等后台钩子收尾，给每场对话的 trace 记上结束
        await system.sessions.shutdown()
        await system.hooks.wait_all()


    return Starlette(
        routes=[
            Route('/',debug_page,methods=['GET']),
            Route('/api/health',health,methods=['GET']),
            Route('/api/sessions',create_session,methods=['POST']),
            Route('/api/sessions/{session_id}',get_session,methods=['GET']),
            Route('/api/sessions/{session_id}/messages',post_message,methods=['POST']),
            Route('/api/sessions/{session_id}/events',events,methods=['GET']),
            Route('/api/sessions/{session_id}/client_tools',put_client_tools,methods=['PUT']),
            Route('/api/sessions/{session_id}/tool_results',post_tool_result,methods=['POST']),
            Route('/api/sessions/{session_id}/cancel',cancel_turn,methods=['POST']),
            Route('/api/sessions/{session_id}/feedback',post_feedback,methods=['POST']),
        ],
        lifespan=lifespan,
        middleware=([Middleware(CORSMiddleware,allow_origins=WEB_CORS_ORIGINS,allow_methods=['GET','POST','PUT'],
                                allow_headers=['Content-Type','Last-Event-ID','X-Engine-Key'])] if WEB_CORS_ORIGINS else [])
                   +([Middleware(SharedKeyMiddleware,key=shared_key)] if shared_key else []),
    )
