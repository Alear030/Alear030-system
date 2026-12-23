"""工具注册：参数说明生成、授权过滤、外部工具的运行时注册与摘除、钩子、预算。"""
import asyncio
import json

from typing import Annotated,Literal

from hook import Hooks,HookResult
from tool import Tool,ToolCallResult
from tool import tool_core


def _call(name:str,arguments,call_id:str='c1')->dict:
    raw = arguments if isinstance(arguments,str) else json.dumps(arguments,ensure_ascii=False)
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':raw}}


# 参数说明完全从函数签名来
def test_schema_from_signature():
    tool = Tool()

    @tool.tool_register(tool_name='search',tool_desc='检索')
    def search(
        query:Annotated[str,'要找的内容'],
        limit:int=5,
        scope:Literal['prd','prototype']='prd',
        tags:list[str]|None=None,
        exact:bool=False,
        ratio:float=0.5,
        options:dict|None=None,
        runtime=None,
        **kwargs,
    )->str:
        return ''

    assert tool.tool_list['search']['parameters'] == {
        'type':'object',
        'properties':{
            'query':{'type':'string','description':'要找的内容'},
            'limit':{'type':'integer','default':5},
            'scope':{'type':'string','enum':['prd','prototype'],'default':'prd'},
            'tags':{'type':'array','items':{'type':'string'}},
            'exact':{'type':'boolean','default':False},
            'ratio':{'type':'number','default':0.5},
            'options':{'type':'object'},
        },
        # 没有默认值的才是必填；runtime 和 **kwargs 不出现在模型可见的参数里
        'required':['query'],
    }


def test_builtin_example_tools():
    # 进程级注册表里自动发现到的示例工具（demo_tool 类别，真实身份不开）
    from tool import tool
    assert {t['function']['name'] for t in tool.get_tools(['basic_tool'])} == {'report_issue'}
    tools = {t['function']['name']:t['function'] for t in tool.get_tools(['demo_tool'])}
    assert set(tools) == {'current_time','date_diff'}
    assert tools['current_time']['parameters'] == {'type':'object','properties':{},'required':[]}
    assert tools['date_diff']['parameters']['required'] == ['start_date','end_date']
    assert tools['date_diff']['parameters']['properties']['start_date']['description'] == '开始日期，格式 YYYY-MM-DD'

    async def scenario():
        ok = await tool.match_tool(_call('date_diff',{'start_date':'2026-12-01','end_date':'2026-12-07'}),tool_autho=['demo_tool'])
        bad = await tool.match_tool(_call('date_diff',{'start_date':'昨天','end_date':'2026-12-07'}),tool_autho=['demo_tool'])
        now = await tool.match_tool(_call('current_time',''),tool_autho=['demo_tool'])
        return ok,bad,now

    ok,bad,now = asyncio.run(scenario())
    assert ok.tool_call_state == 'success' and '6 天' in ok.tool_call_result['content']
    assert bad.tool_call_state == 'error' and bad.tool_call_error['error'] == 'tool_execution_error'
    # 无参工具收到空串参数也能跑
    assert now.tool_call_state == 'success' and '星期' in now.tool_call_result['content']


# 每个工具属于一个授权类别；身份只看得到、也只调得动它被授权的类别
def test_authorization_filter():
    tool = Tool()

    @tool.tool_register(tool_name='read',tool_desc='读',tool_autho='basic_tool')
    def read()->str:
        return 'read ok'

    @tool.tool_register(tool_name='run',tool_desc='跑命令',tool_autho='command_tool')
    def run()->str:
        return 'run ok'

    @tool.tool_register(tool_name='off',tool_desc='关掉的',tool_autho='basic_tool',tool_enabled=False)
    def off()->str:
        return 'off ok'

    assert [t['function']['name'] for t in tool.get_tools(['basic_tool'])] == ['read']
    assert [t['function']['name'] for t in tool.get_tools(['basic_tool','command_tool'])] == ['read','run']
    assert tool.get_tools([]) == []
    assert tool.get_tool_briefs(['basic_tool']) == [{'name':'read','description':'读'}]

    async def scenario():
        denied = await tool.match_tool(_call('run',{}),tool_autho=['basic_tool'])
        disabled = await tool.match_tool(_call('off',{}),tool_autho=['basic_tool'])
        allowed = await tool.match_tool(_call('run',{}),tool_autho=['command_tool'])
        return denied,disabled,allowed

    denied,disabled,allowed = asyncio.run(scenario())
    assert denied.tool_call_error['error'] == 'tool_not_found' and 'run ok' not in denied.tool_call_result['content']
    assert disabled.tool_call_error['error'] == 'tool_not_found'
    assert allowed.tool_call_result['content'] == 'run ok'


# 外部工具（MCP）：运行时带着现成的 JSON Schema 注册进来，断开时摘掉
def test_external_tool_register_and_unregister():
    tool = Tool()
    schema = {
        'type':'object',
        'properties':{'session':{'type':'string','description':'远端自己的参数，碰巧叫 session'},'runtime':{'type':'string'}},
        'required':['session'],
    }
    received = {}

    # 外部工具的参数名不归我们管，所以参数整包给，不按名字展开——叫什么都不会和运行时对象撞
    async def proxy(arguments:dict,runtime)->str:
        received['arguments'] = arguments
        received['session'] = runtime.session
        return '远端结果'

    tool.tool_register(tool_name='site__search',tool_desc='站点检索',tool_autho='mcp_tool',tool_parameters=schema)(proxy)

    # schema 原样采用，不走签名推导
    visible = tool.get_tools(['mcp_tool'])
    assert visible[0]['function']['parameters'] is schema
    assert tool.get_tools(['basic_tool']) == []

    marker = object()
    tcr = asyncio.run(tool.match_tool(_call('site__search',{'session':'abc','runtime':'xyz'}),tool_autho=['mcp_tool'],session=marker))
    assert tcr.tool_call_state == 'success' and tcr.tool_call_result['content'] == '远端结果'
    assert received == {'arguments':{'session':'abc','runtime':'xyz'},'session':marker}

    # 摘除之后模型看不到，硬调也调不动
    assert tool.tool_unregister('site__search') is True
    assert tool.tool_unregister('site__search') is False
    assert tool.get_tools(['mcp_tool']) == []
    gone = asyncio.run(tool.match_tool(_call('site__search',{'session':'abc'}),tool_autho=['mcp_tool']))
    assert gone.tool_call_error['error'] == 'tool_not_found'


# 外部工具想表达「远端自己报错了」时，可以直接返回一个 ToolCallResult
def test_tool_may_return_its_own_result():
    tool = Tool()

    async def proxy(arguments:dict,runtime)->ToolCallResult:
        error = {'error':'remote_error','message':'远端说不行'}
        return ToolCallResult(tool_call_state='error',tool_call_error=error,tool_call_result={'content':json.dumps(error,ensure_ascii=False)})

    tool.tool_register(tool_name='remote',tool_desc='远端',tool_autho='mcp_tool',tool_parameters={'type':'object','properties':{}})(proxy)
    tcr = asyncio.run(tool.match_tool(_call('remote',{},call_id='c9'),tool_autho=['mcp_tool']))

    assert tcr.tool_call_state == 'error' and tcr.tool_call_error['error'] == 'remote_error'
    # 路由键和协议字段由 match_tool 补齐
    assert tcr.tool_call_id == 'c9' and tcr.tool_call_name == 'remote'
    assert tcr.tool_call_result['role'] == 'tool' and tcr.tool_call_result['tool_call_id'] == 'c9'


# 返回值是 dict / list 的转成 JSON 文本；同步工具照常能跑
def test_return_value_rendering():
    tool = Tool()

    @tool.tool_register(tool_name='rows',tool_desc='返回结构化数据')
    def rows()->list:
        return [{'标题':'一'},{'标题':'二'}]

    tcr = asyncio.run(tool.match_tool(_call('rows',{}),tool_autho=['basic_tool']))
    assert json.loads(tcr.tool_call_result['content']) == [{'标题':'一'},{'标题':'二'}]
    assert '标题' in tcr.tool_call_result['content']


# 预算：工具执行有等待上限，结果有长度上限
def test_tool_timeout_and_result_cap(monkeypatch):
    monkeypatch.setattr(tool_core,'TOOL_TIMEOUT_SECONDS',0.05)
    monkeypatch.setattr(tool_core,'TOOL_RESULT_MAX_CHARS',100)
    tool = Tool()

    @tool.tool_register(tool_name='slow',tool_desc='很慢')
    async def slow()->str:
        await asyncio.sleep(5)
        return '永远等不到'

    @tool.tool_register(tool_name='big',tool_desc='很长')
    def big()->str:
        return 'x'*500

    async def scenario():
        return (
            await tool.match_tool(_call('slow',{}),tool_autho=['basic_tool']),
            await tool.match_tool(_call('big',{}),tool_autho=['basic_tool']),
        )

    slow_tcr,big_tcr = asyncio.run(scenario())
    assert slow_tcr.tool_call_error['error'] == 'tool_timeout' and slow_tcr.tool_call_duration_ms is not None
    content = big_tcr.tool_call_result['content']
    assert content.startswith('x'*100) and '原长 500 字符' in content and len(content) < 200


# 同步工具在线程里跑：一个慢的同步工具不卡住事件循环（也就不卡住别的对话）
def test_sync_tool_does_not_block_event_loop():
    import time
    tool = Tool()

    @tool.tool_register(tool_name='sleepy',tool_desc='同步地睡一会')
    def sleepy()->str:
        time.sleep(0.3)
        return '醒了'

    async def scenario():
        ticks = 0
        task = asyncio.create_task(tool.match_tool(_call('sleepy',{}),tool_autho=['basic_tool']))
        while not task.done():
            await asyncio.sleep(0.01)
            ticks += 1
        return task.result(),ticks

    tcr,ticks = asyncio.run(scenario())
    assert tcr.tool_call_result['content'] == '醒了'
    # 工具睡着的 0.3 秒里事件循环一直在转
    assert ticks >= 5


# pre_toolUse 钩子：能拦下调用（拦下的原因成为回执），能改写参数，能按工具名只匹配一部分
def test_pre_tool_use_hook():
    tool = Tool()
    hooks = Hooks()
    seen = []

    @tool.tool_register(tool_name='echo',tool_desc='回声')
    def echo(text:str)->str:
        return f'echo:{text}'

    @tool.tool_register(tool_name='danger',tool_desc='危险动作')
    def danger()->str:
        return '执行了'

    @hooks.register(hook_point='pre_toolUse')
    async def audit(tool_name,tool_args,**kwargs):
        seen.append((tool_name,tool_args))

    @hooks.register(hook_point='pre_toolUse',match={'tool':'danger'})
    def gate(**kwargs):
        return HookResult(block=True,block_reason='这个动作需要人确认')

    @hooks.register(hook_point='pre_toolUse',match={'tool':'echo'})
    def rewrite(tool_args,**kwargs):
        return HookResult(modify_input={'text':tool_args['text'].upper()})

    @hooks.register(hook_point='pre_toolUse')
    def broken(**kwargs):
        raise RuntimeError('钩子自己坏了')

    async def scenario():
        return (
            await tool.match_tool(_call('danger',{}),tool_autho=['basic_tool'],hooks=hooks),
            await tool.match_tool(_call('echo',{'text':'abc'}),tool_autho=['basic_tool'],hooks=hooks),
        )

    blocked,rewritten = asyncio.run(scenario())
    assert blocked.tool_call_error == {'error':'tool_blocked','message':'这次工具调用被拦下：这个动作需要人确认'}
    assert blocked.tool_call_duration_ms is None
    # 一个钩子坏了不影响别的钩子，也不影响工具执行
    assert rewritten.tool_call_result['content'] == 'echo:ABC'
    assert seen == [('danger',{}),('echo',{'text':'abc'})]
