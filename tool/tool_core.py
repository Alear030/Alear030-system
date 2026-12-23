import asyncio
import inspect
import json
import types
import typing

from dataclasses import dataclass,field
from time import perf_counter

from config import TOOL_TIMEOUT_SECONDS,TOOL_RESULT_MAX_CHARS


@dataclass
class ToolCallResult:
    tool_call_id:str = ""                                 # 对回模型那次调用的键
    tool_call_name:str = ""
    tool_call_result:dict = field(default_factory=dict)   # {"role","tool_call_id","content"} 协议消息，回给模型并落盘
    tool_call_state:str = ""                              # waiting / processing / success / error
    tool_call_error:dict = field(default_factory=dict)    # {"error","message"}，与 tool_call_result 里 dumps 的是同一个 dict
    tool_call_duration_ms:float|None = None               # 只量工具函数本体；None 表示没跑到执行这一步


# 工具执行时能拿到的运行时对象，统一装在这一个参数里。
# Alear030 是把 session/agents/hooks/... 逐个注入成同名参数，工具靠 **kwargs 吞掉不用的；
# 这里只占用 runtime 一个名字：外部工具的参数名不归我们管，占的名字越少越不会撞
@dataclass
class ToolRuntime:
    session:typing.Any = None       # 这次调用属于哪场对话
    agent:typing.Any = None         # 哪个身份在调
    tcr:ToolCallResult = None       # 本次调用的结果载体
    emit:typing.Callable = None     # 工具想往外报进度时用：emit(content=dict)


class Tool:

    def __init__(self):
        self.tool_list = {}


    # 工具注册装饰器。两条路：
    # 1. 不给 tool_parameters：参数说明从函数签名推导，模型给的参数按名字展开传入
    # 2. 给了 tool_parameters（外部来源自带 JSON Schema，比如 MCP）：原样采用，
    #    调用时参数整包传入 func(arguments=dict, runtime=ToolRuntime)，不展开
    # tool_scope_ok：受限对话（带访问范围的对话，见 Session.scope）能不能用。默认不能——
    # 一个工具没声明自己会守范围，就当它会越界；外部服务的工具由 mcp.json 的 scope_aware 决定
    def tool_register(self,tool_name:str=None,tool_desc:str='',tool_prompt:str='',tool_enabled:bool=True,tool_autho:str='basic_tool',tool_parameters:dict=None,tool_scope_ok:bool=False,tool_timeout:float|None=None):
        def add_tool(func):
            self.tool_list[tool_name] = {
                'name':tool_name,
                'description':tool_desc,
                'function':func,
                'parameters':tool_parameters if tool_parameters is not None else self._make_parameters(func),
                'prompt':tool_prompt,
                'enabled':tool_enabled,
                'tool_autho':tool_autho,
                'scope_ok':tool_scope_ok,
                'timeout':tool_timeout,
                'raw_arguments':tool_parameters is not None,
                'wants_runtime':'runtime' in inspect.signature(func).parameters,
            }
            return func

        return add_tool


    # 注册的反向操作：运行时接进来的工具（外部服务断开等）要能摘掉，否则模型还会看到已经失效的工具
    def tool_unregister(self,tool_name:str)->bool:
        if tool_name not in self.tool_list:
            return False
        del self.tool_list[tool_name]
        return True


    # 函数签名是模型可见参数的唯一来源：类型标注 → JSON Schema 类型，
    # Annotated[类型,'说明'] 里的字符串 → 参数说明，没有默认值 → 必填
    def _make_parameters(self,func)->dict:
        func_sig = inspect.signature(func)
        try:
            hints = typing.get_type_hints(func,include_extras=True)
        except Exception:
            hints = {}

        func_properties = {}
        func_required = []

        for name,arg in func_sig.parameters.items():
            # runtime 是执行时注入的，模型构造不出来；*args/**kwargs 推不出契约
            if name in ('self','runtime') or arg.kind in (inspect.Parameter.VAR_KEYWORD,inspect.Parameter.VAR_POSITIONAL):
                continue

            schema = self._make_type_schema(hints.get(name,str))

            if arg.default is inspect.Parameter.empty:
                func_required.append(name)
            elif isinstance(arg.default,(str,int,float,bool)):
                schema['default'] = arg.default

            func_properties[name] = schema

        return {'type':'object','properties':func_properties,'required':func_required}


    def _make_type_schema(self,arg_type)->dict:
        type_map = {int:'integer',str:'string',bool:'boolean',float:'number'}
        origin = typing.get_origin(arg_type)

        # Annotated[X,'说明']：X 决定类型，第一个字符串当说明
        if origin is typing.Annotated:
            inner,*metadata = typing.get_args(arg_type)
            schema = self._make_type_schema(inner)
            description = next((m for m in metadata if isinstance(m,str)),None)
            if description:
                schema['description'] = description
            return schema

        # X | None / Optional[X]：按 X 处理，可不可省由默认值决定
        if origin in (typing.Union,types.UnionType):
            inner_types = [t for t in typing.get_args(arg_type) if t is not type(None)]
            return self._make_type_schema(inner_types[0]) if len(inner_types) == 1 else {}

        # Literal['a','b']：枚举
        if origin is typing.Literal:
            values = list(typing.get_args(arg_type))
            return {'type':type_map.get(type(values[0]),'string'),'enum':values}

        if origin is list or arg_type is list:
            item_args = typing.get_args(arg_type)
            return {'type':'array','items':self._make_type_schema(item_args[0] if item_args else str)}

        if origin is dict or arg_type is dict:
            return {'type':'object'}

        return {'type':type_map.get(arg_type,'string')}


    # 取某个身份可见的工具表。每次调模型前现取，不存快照：
    # 运行时注册/摘除的工具下一次调用就生效，不需要 Alear030 那套 refresh_tool_list
    # extra 是某场对话自己的工具（浏览器声明的客户端工具），形状和 tool_list 的条目一样
    # scoped：这场对话带访问范围时只给声明了 scope_ok 的工具；extra（浏览器声明的工具）在浏览器那头执行，范围由那边管
    def get_tools(self,tool_autho:list,extra:dict|None=None,scoped:bool=False)->list:
        tools = []
        for tool in [*self.tool_list.values(),*(extra or {}).values()]:
            if not tool['enabled'] or tool['tool_autho'] not in tool_autho:
                continue
            if scoped and tool['name'] in self.tool_list and not tool.get('scope_ok'):
                continue
            description = tool['description']
            if tool['prompt']:
                description += '\n\n'+tool['prompt']
            tools.append({
                'type':'function',
                'function':{
                    'name':tool['name'],
                    'description':description,
                    'parameters':tool['parameters'],
                }
            })
        return tools


    # 只要名字和一句话描述，给提示词分块罗列工具时用
    def get_tool_briefs(self,tool_autho:list)->list:
        return [
            {'name':tool['name'],'description':tool['description']}
            for tool in self.tool_list.values()
            if tool['enabled'] and tool['tool_autho'] in tool_autho
        ]


    # 工具调用唯一入口：授权检查 → 参数解析 → pre_toolUse 钩子 → 执行 → 异常收口。
    # 永不抛异常，成败都收进 ToolCallResult：失败对模型来说是一条可读的回执，不是循环的事故
    # tool_call 是 OpenAI 格式的 dict：{"id","type","function":{"name","arguments"}}
    async def match_tool(self,tool_call:dict,tool_autho:list,session=None,agent=None,hooks=None,emit=None,extra_tools:dict|None=None,scoped:bool=False)->ToolCallResult:
        function = tool_call.get('function') or {}
        tool_name = function.get('name') or ''
        tcr = ToolCallResult(tool_call_id=tool_call.get('id') or '',tool_call_name=tool_name)

        # 没注册和没授权回同一句话：模型可见的 tools 里本来就没有它，
        # 走到这里要么是模型编的名字，要么是有人想借模型的手调它不该碰的工具
        entry = self.tool_list.get(tool_name) or (extra_tools or {}).get(tool_name)
        # 受限对话看不到没声明 scope_ok 的工具，模型硬调也回同一句话
        hidden = scoped and tool_name in self.tool_list and not entry.get('scope_ok')
        if not entry or not entry['enabled'] or entry['tool_autho'] not in tool_autho or hidden:
            return self._error_result(tcr,'tool_not_found',f'工具 {tool_name} 不存在，或当前身份不可用。',emit)

        # 参数解析：失败不能当成空参数继续执行。空串按无参处理（有的渠道对无参工具给空串）
        raw_arguments = function.get('arguments')
        try:
            tool_args = json.loads(raw_arguments) if (raw_arguments or '').strip() else {}
        except (json.JSONDecodeError,TypeError) as ee:
            return self._error_result(tcr,'invalid_tool_arguments',f'工具参数不是合法 JSON：{ee}。请修正参数后重新调用。',emit)
        if not isinstance(tool_args,dict):
            return self._error_result(tcr,'invalid_tool_arguments','工具参数必须是 JSON object，请修正参数后重新调用。',emit)

        runtime = ToolRuntime(session=session,agent=agent,tcr=tcr,emit=emit)
        match_ctx = {'tool':tool_name,'tool_autho':entry['tool_autho']}

        # pre_toolUse 钩子：可以拦下这次调用，也可以改写参数；钩子自己出错按工具失败处理
        if hooks:
            try:
                hook_results = await hooks.trigger(
                    hook_point='pre_toolUse',
                    match_ctx=match_ctx,
                    session=session,agent=agent,tool_name=tool_name,tool_args=dict(tool_args),runtime=runtime,
                )
            except Exception as ee:
                return self._error_result(tcr,'tool_execution_error',f'pre_toolUse hook 执行失败：{type(ee).__name__}: {ee}。',emit)
            for hr in hook_results:
                if hr.block:
                    return self._error_result(tcr,'tool_blocked',f'这次工具调用被拦下：{hr.block_reason or "未说明原因"}',emit)
                if hr.modify_input:
                    tool_args.update(hr.modify_input)

        tcr.tool_call_state = 'processing'
        if emit:
            emit(content=tool_call_event(tcr))

        tool_func = entry['function']
        if entry['raw_arguments']:
            call_kwargs = {'arguments':tool_args,'runtime':runtime}
        else:
            call_kwargs = dict(tool_args)
            if entry['wants_runtime']:
                call_kwargs['runtime'] = runtime

        # 只夹住工具函数本体：外层量的是 match_tool 整段，两个数相减即引擎自身开销
        timeout = entry.get('timeout') or TOOL_TIMEOUT_SECONDS
        tool_func_start = perf_counter()
        try:
            # 同步函数丢进线程跑：一个慢工具不能卡住同一进程里的其他对话
            if inspect.iscoroutinefunction(tool_func):
                running = tool_func(**call_kwargs)
            else:
                running = asyncio.to_thread(tool_func,**call_kwargs)
            tool_call_return = await asyncio.wait_for(running,timeout=timeout)
        except asyncio.TimeoutError as ee:
            tcr.tool_call_duration_ms = round((perf_counter()-tool_func_start)*1000,3)
            self._error_result(tcr,'tool_timeout',f'工具执行超过 {timeout} 秒没有返回，已放弃等待。',emit=None)
            await self._apply_error_hooks(hooks,match_ctx,session,agent,tool_name,tool_args,tcr,ee)
            self._cap_content(tcr)
            if emit:
                emit(content=tool_call_event(tcr))
            return tcr
        except Exception as ee:
            # 失败也算耗时：工具跑了一半才炸，那段时间照样花掉了
            tcr.tool_call_duration_ms = round((perf_counter()-tool_func_start)*1000,3)
            self._error_result(tcr,'tool_execution_error',f'工具执行失败：{type(ee).__name__}: {ee}。请根据错误修正后重试。',emit=None)
            await self._apply_error_hooks(hooks,match_ctx,session,agent,tool_name,tool_args,tcr,ee)
            self._cap_content(tcr)
            if emit:
                emit(content=tool_call_event(tcr))
            return tcr
        tool_func_duration_ms = round((perf_counter()-tool_func_start)*1000,3)

        # 工具自己返回 ToolCallResult 的（外部工具要表达「远端报错」时用）直接采用，补齐路由键；
        # 其余返回值转成文本
        if isinstance(tool_call_return,ToolCallResult):
            tcr = tool_call_return
            tcr.tool_call_id = tool_call.get('id') or ''
            tcr.tool_call_name = tool_name
            tcr.tool_call_result.setdefault('role','tool')
            tcr.tool_call_result['tool_call_id'] = tcr.tool_call_id
            tcr.tool_call_state = tcr.tool_call_state or 'success'
        else:
            if isinstance(tool_call_return,(dict,list)):
                content = json.dumps(tool_call_return,ensure_ascii=False)
            else:
                content = '' if tool_call_return is None else str(tool_call_return)
            tcr.tool_call_state = 'success'
            tcr.tool_call_result = {'role':'tool','tool_call_id':tcr.tool_call_id,'content':content}

        tcr.tool_call_duration_ms = tool_func_duration_ms
        if tcr.tool_call_state == 'error':
            await self._apply_error_hooks(hooks,match_ctx,session,agent,tool_name,tool_args,tcr,tcr.tool_call_error or None)
        if hooks:
            hook_results = await hooks.trigger(
                hook_point='post_tool_call',
                match_ctx=match_ctx,
                session=session,agent=agent,tool_name=tool_name,tool_args=dict(tool_args),tcr=tcr,
            )
            for hr in hook_results:
                if hr.modify_output is not None:
                    tcr.tool_call_result['content'] = hr.modify_output
                    break

        # 结果长度上限：告诉模型被截了多少，它可以自己决定换个更窄的查法
        self._cap_content(tcr)
        if emit:
            emit(content=tool_call_event(tcr))
        return tcr


    def _cap_content(self,tcr:ToolCallResult):
        content = tcr.tool_call_result.get('content') or ''
        if len(content) > TOOL_RESULT_MAX_CHARS:
            tcr.tool_call_result['content'] = f'{content[:TOOL_RESULT_MAX_CHARS]}\n\n[结果超长已截断，原长 {len(content)} 字符]'


    # 工具出错/超时/返回错误时让 on_tool_error 钩子有机会把报错翻译成模型可自修正的提示；
    # tcr.tool_call_state 和 tcr.tool_call_error 保持原样，trace 仍能查到真实错误
    async def _apply_error_hooks(self,hooks,match_ctx:dict,session,agent,tool_name:str,tool_args:dict,tcr:ToolCallResult,error):
        if not hooks:
            return
        hook_results = await hooks.trigger(
            hook_point='on_tool_error',
            match_ctx=match_ctx,
            session=session,agent=agent,tool_name=tool_name,tool_args=dict(tool_args),tcr=tcr,error=error,
        )
        for hr in hook_results:
            if hr.modify_output is not None:
                tcr.tool_call_result['content'] = hr.modify_output
                break


    # 失败回执统一构造：先落结构化再 dumps 同一个 dict，两处必然同源
    def _error_result(self,tcr:ToolCallResult,error_key:str,message:str,emit=None)->ToolCallResult:
        tcr.tool_call_error = {'error':error_key,'message':message}
        tcr.tool_call_result = {'role':'tool','tool_call_id':tcr.tool_call_id,'content':json.dumps(tcr.tool_call_error,ensure_ascii=False)}
        tcr.tool_call_state = 'error'
        if emit:
            emit(content=tool_call_event(tcr))
        return tcr


# 工具调用状态往显示端发的样子。结果只带开头一段：完整原文在对话文件和 trace 里，显示端不需要整块
TOOL_EVENT_RETURN_PREVIEW_CHARS = 2000

def tool_call_event(tcr:ToolCallResult,tool_call_args:str=None)->dict:
    event = {
        'tool_call_id':tcr.tool_call_id,
        'tool_call_name':tcr.tool_call_name,
        'tool_call_state':tcr.tool_call_state,
    }
    if tool_call_args is not None:
        event['tool_call_args'] = tool_call_args
    if tcr.tool_call_error:
        event['tool_call_error'] = tcr.tool_call_error
    if tcr.tool_call_state in ('success','error'):
        event['tool_call_return'] = (tcr.tool_call_result.get('content') or '')[:TOOL_EVENT_RETURN_PREVIEW_CHARS]
        event['tool_func_ms'] = tcr.tool_call_duration_ms
    return event


# 进程级注册表：注册的是「有哪些工具」，不含任何一场对话的状态
tool = Tool()
