import asyncio
import json
import re
import uuid

from config import CLIENT_TOOL_TIMEOUT_SECONDS


# 「交给浏览器执行」的工具（客户端工具）：一场对话自己的工具，由显示端在开对话时声明，
# 引擎原样给模型看；模型调用时引擎把调用发给这场对话的浏览器，等它把结果送回来。
#
# 为什么由浏览器声明：这类工具只有浏览器能执行，也只有它知道当前页面能做什么。
# 引擎因此不认识任何具体系统的页面——小P 的面板声明小P 的页面工具，
# 业务系统的前端声明它自己的，引擎一行不改。
#
# 一场对话同一时刻只认一个执行端：最后一条带 executor=1 连上事件流的连接。
# 别的标签页也能看到 ClientToolCall 事件，但事件里写明了执行端编号，它们不动手。

# 没有执行端时先等一会儿再判失败：浏览器的事件流断线重连通常几秒内就回来
EXECUTOR_GRACE_SECONDS = 5

NAME_PATTERN = re.compile(r'^[A-Za-z][A-Za-z0-9_-]{0,63}$')
MAX_TOOLS = 32
MAX_SPEC_CHARS = 20000


class ClientToolError(ValueError):
    pass


def validate_specs(specs,reserved:set)->dict:
    """检查浏览器声明的工具，返回 {name: spec}。不合规就整批拒绝，免得模型看到半套工具。"""
    if not isinstance(specs,list):
        raise ClientToolError('client_tools 要是数组')
    if len(specs) > MAX_TOOLS:
        raise ClientToolError(f'一场对话最多声明 {MAX_TOOLS} 个客户端工具')
    if len(json.dumps(specs,ensure_ascii=False)) > MAX_SPEC_CHARS:
        raise ClientToolError('客户端工具的声明太长')
    out = {}
    for spec in specs:
        if not isinstance(spec,dict):
            raise ClientToolError('每个工具要是对象')
        name = spec.get('name')
        if not isinstance(name,str) or not NAME_PATTERN.match(name):
            raise ClientToolError(f'工具名 {name!r} 不合规：字母开头，只用字母数字下划线横线，最长 64')
        if name in reserved or name.startswith('mcp__'):
            raise ClientToolError(f'工具名 {name} 和服务端的工具重名')
        if name in out:
            raise ClientToolError(f'工具名 {name} 重复')
        parameters = spec.get('parameters') or {'type':'object','properties':{}}
        if not isinstance(parameters,dict) or parameters.get('type') != 'object':
            raise ClientToolError(f'工具 {name} 的 parameters 要是 type=object 的 JSON Schema')
        timeout = spec.get('timeout',CLIENT_TOOL_TIMEOUT_SECONDS)
        if not isinstance(timeout,(int,float)) or not 1 <= timeout <= CLIENT_TOOL_TIMEOUT_SECONDS*4:
            raise ClientToolError(f'工具 {name} 的 timeout 要在 1 到 {CLIENT_TOOL_TIMEOUT_SECONDS*4} 秒之间')
        out[name] = {'name':name,'description':str(spec.get('description') or ''),'parameters':parameters,'timeout':timeout}
    return out


class ClientTools:

    def __init__(self,session):
        self.session = session
        self.specs:dict = {}            # name → {name, description, parameters, timeout}
        self.executor_id:str|None = None
        self._executor_ready = asyncio.Event()
        self.pending:dict = {}          # tool_call_id → (Future, 调用内容)
        self.expired:dict = {}          # 没等到结果就摘掉的调用（超时、被取消）：tool_call_id → 工具名，认迟到的结果用


    def declare(self,specs:dict):
        self.specs = specs


    # 给 Tool 用的条目，形状和进程级注册表里的一样，这样授权、钩子、超时、trace 都走同一条路
    def entries(self)->dict:
        return {
            name:{
                'name':name,'description':spec['description'],'parameters':spec['parameters'],'prompt':'',
                'enabled':True,'tool_autho':'browser_tool','raw_arguments':True,'wants_runtime':True,
                'timeout':spec['timeout'],'function':self.forward,
            }
            for name,spec in self.specs.items()
        }


    def attach_executor(self)->str:
        self.executor_id = uuid.uuid4().hex[:12]
        self._executor_ready.set()
        return self.executor_id


    def detach_executor(self,executor_id:str):
        if self.executor_id == executor_id:
            self.executor_id = None
            self._executor_ready.clear()


    async def forward(self,arguments:dict,runtime=None):
        from tool import ToolCallResult

        tcr = runtime.tcr
        if not self.executor_id:
            try:
                await asyncio.wait_for(self._executor_ready.wait(),timeout=EXECUTOR_GRACE_SECONDS)
            except asyncio.TimeoutError:
                pass
        if not self.executor_id:
            error = {'error':'no_executor','message':'现在没有浏览器连着这场对话，页面工具执行不了。'}
            return ToolCallResult(tool_call_result={'role':'tool','content':json.dumps(error,ensure_ascii=False)},
                                  tool_call_state='error',tool_call_error=error)

        future = asyncio.get_running_loop().create_future()
        call = {'tool_call_id':tcr.tool_call_id,'tool_call_name':tcr.tool_call_name,'arguments':arguments}
        self.pending[tcr.tool_call_id] = (future,call)
        try:
            self.session.emit('ClientToolCall',{**call,'executor':self.executor_id})
            content,is_error,images = await future
        finally:
            # 超时、被取消、正常返回都要摘掉：之后再送来的结果不再回填这次调用
            self.pending.pop(tcr.tool_call_id,None)
            # 任务被取消时它等着的 future 也跟着取消，所以「已取消」和「没完成」都算没等到
            if future.cancelled() or not future.done():
                self.expired[tcr.tool_call_id] = tcr.tool_call_name
                while len(self.expired) > 50:
                    self.expired.pop(next(iter(self.expired)))

        if is_error:
            error = {'error':'client_tool_error','message':content}
            return ToolCallResult(tool_call_result={'role':'tool','content':json.dumps(error,ensure_ascii=False)},
                                  tool_call_state='error',tool_call_error=error)
        # 结果带图（比如页面截图）：文字照常是工具结果，图的引用挂在旁边，发给模型时才换成图（见 session_image.py）
        if images:
            return ToolCallResult(tool_call_result={'role':'tool','content':content,'images':images},tool_call_state='success')
        return content

    _forward = forward


    def resolve(self,tool_call_id:str,content,is_error:bool=False,images:list[str]|None=None)->bool:
        """浏览器送回结果。只认这场对话里确实在等的调用，其余丢弃。"""
        future,_ = self.pending.get(tool_call_id,(None,None))
        if not future or future.done():
            return False
        if not isinstance(content,str):
            content = json.dumps(content,ensure_ascii=False)
        future.set_result((content,bool(is_error),images or []))
        return True


    def is_pending(self,tool_call_id)->bool:
        future,_ = self.pending.get(tool_call_id,(None,None)) if isinstance(tool_call_id,str) else (None,None)
        return bool(future) and not future.done()


    # 还在等结果的调用。新执行端接手时（换了标签页、页面刷新）从这里拿，接着执行
    def pending_calls(self)->list:
        return [call for _,call in self.pending.values()]
