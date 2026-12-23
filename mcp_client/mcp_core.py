import asyncio
import contextlib
import json
import logging
import os

from datetime import timedelta
from pathlib import Path

from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from tool import Tool,ToolCallResult

from .mcp_config import McpConfigError,load_servers,resolve

logger = logging.getLogger('alear030_system.mcp')

CONNECT_TIMEOUT_SECONDS = 30
# 受限对话开场时向服务要它那一份说明，等这么久；要不到就不给这个服务的说明（不拿不受限的那份顶）
SCOPED_PROMPT_TIMEOUT_SECONDS = 10
# 声明了 scope_aware 的服务要提供这个 prompt：参数 scope，返回受限对话用的服务说明
SCOPED_PROMPT_NAME = 'scoped_instructions'
# 远端工具的等待上限交给 match_tool 的 TOOL_TIMEOUT_SECONDS 统一管，这里不再另设一层


# MCP 客户端：把 mcp.json 里的外部服务接进工具表。
#
# 和 Alear030 的区别：那边应用层是同步的，要起一个线程跑事件循环；这里本身就是 asyncio，
# 但同一条约束还在——stdio/http 客户端内部是 anyio 的 task group，进出必须在同一个 task 里。
# 所以连接和断开都放在一个常驻的 supervisor task 里做（_supervise），调用工具则从各场对话
# 自己的 task 里直接发：call_tool 只是往流里写一条请求再等回复，不碰 cancel scope。
#
# 远端工具注册成 mcp__{服务名}__{工具名}，授权类别 mcp_tool；服务名用 mcp.json 里的 key，
# 不用服务自报的名字，两个服务自报同名也不会撞。
#
# 访问范围（Session.scope）：mcp.json 里写了 "scope_aware": true 的服务表示它会守范围——
# 受限对话调它的工具时，范围放在 MCP 请求的 _meta.scope 里（协议自带的带外字段，不在工具参数里，模型看不见也填不了）；
# 受限对话的系统提示里，它的说明换成 prompts/get scoped_instructions(scope) 的结果。
# 没写 scope_aware 的服务，受限对话里看不到它的工具和说明
class McpManager:

    def __init__(self,tool:Tool,config_path:Path|None):
        self.tool = tool
        self.config_path = config_path
        self.status = {}            # server_key → {'state','tools','error'}，给 /api/health 看
        # 各服务 initialize 时自报的使用说明（MCP 的 instructions）。和工具说明一样是服务给的内容，
        # 引擎不解读，原样拼进系统提示（见 main.build_system 的 mcp_prompt 块）
        self.instructions = {}
        self.scope_aware = {}       # server_key → 是否声明会守访问范围
        self._clients = {}          # server_key → 已连上的 ClientSession（受限对话开场取说明用）
        self._registered = []
        self._task = None
        self._stop = None


    async def start(self):
        """连上所有服务再返回；单个服务失败只记进 status，不影响别的服务和引擎启动。"""
        servers = load_servers(self.config_path)
        if not servers:
            return
        self._stop = asyncio.Event()
        ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._supervise(servers,ready),name='mcp-supervisor')
        await ready


    async def stop(self):
        if not self._task:
            return
        self._stop.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._task,timeout=15)
        self._task = None


    async def _supervise(self,servers:dict,ready):
        try:
            async with contextlib.AsyncExitStack() as stack:
                for key,entry in servers.items():
                    await self._connect(stack,key,entry)
                ready.set_result(None)
                await self._stop.wait()
        except Exception as ee:
            # 走到这里多半是某个服务在关闭时报错；工具已经要摘掉了，记一笔就行
            logger.warning('MCP 服务关闭时出错：%s: %s',type(ee).__name__,ee)
        finally:
            if not ready.done():
                ready.set_result(None)
            for name in self._registered:
                self.tool.tool_unregister(name)
            self._registered = []
            self.instructions = {}
            self._clients = {}
            for st in self.status.values():
                if st['state'] == 'connected':
                    st['state'] = 'closed'


    async def _connect(self,stack:contextlib.AsyncExitStack,key:str,entry:dict):
        aware = entry.get('scope_aware') is True
        self.scope_aware[key] = aware
        try:
            params = resolve(key,entry)
        except (McpConfigError,ValueError) as ee:
            self.status[key] = {'state':'skipped','tools':0,'error':str(ee)}
            logger.warning('MCP 服务 %s 跳过：%s',key,ee)
            return

        # 每个服务一层自己的 ExitStack：连到一半失败时只回收它自己，不牵连已经连上的
        sub = contextlib.AsyncExitStack()
        try:
            async def open_session():
                if params['type'] == 'stdio':
                    env = {**os.environ,**params['env']} if params['env'] else None
                    read,write = await sub.enter_async_context(stdio_client(StdioServerParameters(
                        command=params['command'],args=params['args'],env=env,cwd=params['cwd'])))
                else:
                    read,write,_ = await sub.enter_async_context(streamablehttp_client(
                        params['url'],headers=params['headers'],timeout=params['timeout']))
                session = await sub.enter_async_context(ClientSession(read,write))
                init = await session.initialize()
                return session,(await session.list_tools()).tools,(getattr(init,'instructions',None) or '').strip()

            # 用 asyncio.timeout 而不是 wait_for：wait_for 会把协程包进新 task，
            # 客户端的 task group 就会在那个 task 里进入、却在 supervisor 里退出
            async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                session,tools,instructions = await open_session()
        except BaseException as ee:
            with contextlib.suppress(BaseException):
                await sub.aclose()
            if isinstance(ee,(KeyboardInterrupt,SystemExit)):
                raise
            message = 'connect timeout' if isinstance(ee,TimeoutError) else f'{type(ee).__name__}: {ee}'
            self.status[key] = {'state':'error','tools':0,'error':message}
            logger.warning('MCP 服务 %s 连接失败：%s',key,message)
            return

        stack.push_async_callback(sub.aclose)
        for remote in tools:
            name = f'mcp__{key}__{remote.name}'
            self.tool.tool_register(
                tool_name=name,
                tool_desc=remote.description or '',
                tool_autho='mcp_tool',
                tool_parameters=remote.inputSchema or {'type':'object','properties':{}},
                tool_scope_ok=aware,
            )(self._make_proxy(session,remote.name,aware))
            self._registered.append(name)
        if instructions:
            self.instructions[key] = instructions
        self._clients[key] = session
        self.status[key] = {'state':'connected','tools':len(tools),'error':None}
        logger.info('MCP 服务 %s 已连接，%d 个工具',key,len(tools))


    def _make_proxy(self,session:ClientSession,remote_name:str,scope_aware:bool=False):
        async def proxy(arguments:dict,runtime=None):
            scope = getattr(getattr(runtime,'session',None),'scope',None)
            # 工具表那层已经不让受限对话看到不守范围的服务；这里再挡一道，万一漏过来也不发出去
            if scope is not None and not scope_aware:
                raise RuntimeError('这个外部服务不对受限对话开放')
            try:
                if scope is None:
                    result = await session.call_tool(remote_name,arguments)
                else:
                    result = await session.call_tool(remote_name,arguments,meta={'scope':scope})
            except Exception as ee:
                # 传输层失败（服务进程挂了、连接断了）：交回 match_tool 收成 tool_execution_error
                raise RuntimeError(f'MCP 调用失败：{type(ee).__name__}: {ee}') from ee
            content = render_result(result)
            if result.isError:
                # 远端工具自己报错：把它的原话给模型，让模型据此修正；形状和引擎自己的失败回执一致
                error = {'error':'remote_tool_error','message':content}
                return ToolCallResult(tool_call_result={'role':'tool','content':json.dumps(error,ensure_ascii=False)},
                                      tool_call_state='error',tool_call_error=error)
            return content
        return proxy


    async def scoped_instructions(self,scope:str)->dict:
        """受限对话开场用：向每个守范围的服务要它那份说明。要不到的服务不给说明，不拿不受限的那份顶。"""
        out = {}
        for key,session in list(self._clients.items()):
            if not self.scope_aware.get(key):
                continue
            try:
                async with asyncio.timeout(SCOPED_PROMPT_TIMEOUT_SECONDS):
                    got = await session.get_prompt(SCOPED_PROMPT_NAME,{'scope':scope})
            except Exception as ee:
                logger.warning('MCP 服务 %s 取受限说明失败：%s: %s',key,type(ee).__name__,ee)
                continue
            text = '\n\n'.join(m.content.text for m in got.messages if getattr(m.content,'type','') == 'text').strip()
            if text:
                out[key] = text
        return out


    def render_prompt(self,instructions:dict,scoped:bool=False)->str:
        """外部服务说明拼成系统提示里的一块。scoped：受限对话用，只提守范围的服务，不提 report_issue（受限对话没有）。"""
        parts = [f'# 外部服务 {key} 的使用说明\n\n{text}' for key,text in instructions.items()]
        # 没连上的服务，它的工具不会出现；告诉模型一声，免得它以为本来就没有、或者照着旧印象去找
        down = [key for key,st in self.status.items() if st.get('state') == 'error' and (not scoped or self.scope_aware.get(key))]
        if down:
            tail = '用户问到相关内容时如实说明。' if scoped else '用户问到相关内容时如实说明，并用 report_issue 报告。'
            parts.append('# 暂时不可用的外部服务\n\n'+'、'.join(down)+' 这次没有连上，它们的工具现在不可用。'+tail)
        return '\n\n'.join(parts)


def render_result(result)->str:
    """远端结果转成给模型的文本：优先 content blocks；没有 blocks 才用 structuredContent。
    非文本内容不进历史，一张 base64 图就能把上下文顶爆，只留占位。"""
    parts = []
    for block in result.content or []:
        kind = getattr(block,'type','')
        if kind == 'text':
            parts.append(block.text)
        elif kind == 'image':
            parts.append(f'[图片 约 {len(block.data)*3//4//1024}KB 已省略]')
        elif kind == 'resource':
            res = block.resource
            parts.append(getattr(res,'text',None) or f'[资源 {res.uri} 已省略]')
        else:
            parts.append(f'[{kind} 内容已省略]')
    if parts:
        return '\n'.join(parts)
    if result.structuredContent is not None:
        return json.dumps(result.structuredContent,ensure_ascii=False)
    # 空串回给模型分不清「没查到」和「调用出了问题」，明说
    return '（工具执行成功，但没有返回任何内容）'
