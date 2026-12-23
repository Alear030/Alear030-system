"""扩展钩子点：post_tool_call（审计/脱敏）、on_tool_error（异常/超时/工具错误改写）、钩子故障隔离。"""
import asyncio
import json

from hook import Hooks,HookResult
from tool import Tool,ToolCallResult,tool_core


def _call(name:str,arguments:dict,call_id:str='c1')->dict:
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


def test_post_tool_call_audit_and_modify_output():
    tool = Tool()
    hooks = Hooks()
    audited = []

    @tool.tool_register(tool_name='secret',tool_desc='返回含敏感信息的文本')
    def secret(token:str)->str:
        return f'token={token}'

    @hooks.register(hook_point='post_tool_call')
    async def audit(tool_name,tool_args,tcr,**kwargs):
        audited.append((tool_name,tool_args,tcr.tool_call_state))

    @hooks.register(hook_point='post_tool_call',match={'tool':'secret'})
    def redact(tcr,**kwargs):
        return HookResult(modify_output=tcr.tool_call_result['content'].replace('abc123','***'))

    @hooks.register(hook_point='post_tool_call')
    def broken(**kwargs):
        raise RuntimeError('post hook exploded')

    tcr = asyncio.run(tool.match_tool(_call('secret',{'token':'abc123'}),tool_autho=['basic_tool'],hooks=hooks))
    assert tcr.tool_call_state == 'success'
    assert tcr.tool_call_result['content'] == 'token=***'
    assert audited == [('secret',{'token':'abc123'},'success')]


def test_on_tool_error_for_exception_timeout_and_returned_error(monkeypatch):
    monkeypatch.setattr(tool_core,'TOOL_TIMEOUT_SECONDS',0.05)
    tool = Tool()
    hooks = Hooks()
    seen_errors = []

    @tool.tool_register(tool_name='boom',tool_desc='抛异常')
    def boom()->str:
        raise ValueError('bad input')

    @tool.tool_register(tool_name='slow',tool_desc='超时')
    async def slow()->str:
        await asyncio.sleep(5)
        return 'never'

    @tool.tool_register(tool_name='remote',tool_desc='返回错误')
    async def remote()->ToolCallResult:
        err = {'error':'remote_503','message':'service down'}
        return ToolCallResult(tool_call_state='error',tool_call_error=err,tool_call_result={'content':json.dumps(err)})

    @hooks.register(hook_point='on_tool_error')
    def rewrite(tool_name,tcr,error,**kwargs):
        seen_errors.append((tool_name,tcr.tool_call_error.get('error'),type(error).__name__))
        return HookResult(modify_output=f'[已提示修正] {tool_name} 暂不可用，请换一种方法。')

    @hooks.register(hook_point='on_tool_error')
    def broken(**kwargs):
        raise RuntimeError('error hook exploded')

    async def scenario():
        return (
            await tool.match_tool(_call('boom',{}),tool_autho=['basic_tool'],hooks=hooks),
            await tool.match_tool(_call('slow',{}),tool_autho=['basic_tool'],hooks=hooks),
            await tool.match_tool(_call('remote',{}),tool_autho=['basic_tool'],hooks=hooks),
        )

    r_boom,r_slow,r_remote = asyncio.run(scenario())
    # 原始错误状态与 error 字段保留给 trace，回给模型的内容已被替换
    assert r_boom.tool_call_state == 'error' and r_boom.tool_call_error['error'] == 'tool_execution_error'
    assert r_boom.tool_call_result['content'].startswith('[已提示修正] boom')
    assert r_slow.tool_call_state == 'error' and r_slow.tool_call_error['error'] == 'tool_timeout'
    assert r_slow.tool_call_result['content'].startswith('[已提示修正] slow')
    assert r_remote.tool_call_state == 'error' and r_remote.tool_call_error['error'] == 'remote_503'
    assert r_remote.tool_call_result['content'].startswith('[已提示修正] remote')
    assert [e[0] for e in seen_errors] == ['boom','slow','remote']
