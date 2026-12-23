import asyncio
import inspect
import logging

from dataclasses import dataclass
from typing import Callable

logger = logging.getLogger('alear030_system.hook')


# 钩子的返回值，决定主流程怎么响应
@dataclass
class HookResult:
    block:bool = False                # 拦下后续动作（pre_toolUse 上就是不执行这次工具调用）
    block_reason:str = ''             # 拦下的原因，会写进回给模型的失败回执
    modify_input:dict|None = None     # 非空时用它改写工具入参
    modify_output:str|None = None     # 非空时用它替换工具回给模型的结果文本（post_tool_call / on_tool_error）


@dataclass
class HookDef:
    func:Callable                     # 钩子函数本身，同步或 async 都行
    background:bool = False           # True=丢到后台不等结果；False=当场跑完拿结果
    match:dict|list[dict]|None = None # None=无条件触发；{"tool":"x"}=只在上下文对得上时触发
    order:int = 0
    enabled:bool = True


# 钩子点（循环和对话容器在这些时机通知）：
#   before_session  一场对话建好之后            kwargs: session
#   before_loop     一轮开始、调模型之前        kwargs: session, source, message
#   pre_toolUse     每次工具执行之前            kwargs: session, agent, tool_name, tool_args, runtime
#   post_tool_call  每次工具执行完成之后        kwargs: session, agent, tool_name, tool_args, tcr
#   on_tool_error   工具出错/超时/返回错误时    kwargs: session, agent, tool_name, tool_args, tcr, error
#   on_compaction   上下文压缩完成后            kwargs: session, compacted_count, kept_count, summary, before_tokens, after_tokens
#   after_loop      一轮结束（成败都触发）      kwargs: session
#   after_session   一场对话从内存里放掉之前    kwargs: session
# 钩子是进程级注册的，运行时不存任何一场对话的东西：哪场对话触发的，看传进来的 session
class Hooks:

    def __init__(self):
        self._hooks:dict[str,list[HookDef]] = {}
        # 还没跑完的后台钩子，退出前靠 wait_all 收尾
        self._pending:set[asyncio.Task] = set()

    def register(self,hook_point:str,background:bool=False,match:dict|list[dict]|None=None,order:int=0,enabled:bool=True):
        def add_hook(func):
            self._hooks.setdefault(hook_point,[]).append(
                HookDef(func=func,background=background,match=match,order=order,enabled=enabled)
            )
            self._hooks[hook_point].sort(key=lambda h:h.order)
            return func
        return add_hook

    # 通知挂在某个点上的所有钩子。返回值只含同步钩子的结果
    async def trigger(self,hook_point:str,match_ctx:dict|None=None,**kwargs)->list[HookResult]:
        results:list[HookResult] = []

        for hook_def in self._hooks.get(hook_point,[]):
            if not hook_def.enabled or not self._match(hook_def,match_ctx):
                continue

            if hook_def.background:
                task = asyncio.create_task(self._run(hook_def,kwargs))
                self._pending.add(task)
                task.add_done_callback(self._pending.discard)
                continue

            result = await self._run(hook_def,kwargs)
            if isinstance(result,HookResult):
                results.append(result)

        return results

    # 钩子内部报错不能让主流程崩：记下来，当它没返回
    async def _run(self,hook_def:HookDef,kwargs:dict):
        try:
            result = hook_def.func(**kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result
        except Exception as ee:
            logger.error('hook_error %s: %s: %s',getattr(hook_def.func,'__name__','?'),type(ee).__name__,ee)
            return None

    # match 写成 list 表示「满足其中任意一组就算」；单个 dict 要求每个 key 都对得上
    def _match(self,hook_def:HookDef,ctx:dict|None)->bool:
        if hook_def.match is None:
            return True
        if ctx is None:
            return False
        if isinstance(hook_def.match,list):
            return any(all(ctx.get(k) == v for k,v in m.items()) for m in hook_def.match)
        return all(ctx.get(k) == v for k,v in hook_def.match.items())

    # 等全部后台钩子跑完，服务退出前调用
    async def wait_all(self):
        if self._pending:
            await asyncio.gather(*list(self._pending),return_exceptions=True)


# 进程级注册表
hooks = Hooks()
