"""给模型看的资源信号与问题出口：用量行、迟到的浏览器结果、report_issue、MCP 空结果与没连上。"""
import asyncio
import json

import httpx

from types import SimpleNamespace

from mcp_client.mcp_core import render_result
from tests.fake_model import text_reply
from tests.test_client_tools import PAGE_TOOLS
from tests.test_loop import _trace_lines
from tests.test_web import server  # noqa: F401  复用起服务的 fixture


def _call(name:str,arguments:dict,call_id:str='c1')->dict:
    return {'id':call_id,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


# 用量行写上限和已用量；迟到的浏览器结果附在后面，取走即清
def test_budget_note_and_late_results(make_system):
    system,_ = make_system([text_reply('好')])

    async def scenario():
        session = await system.sessions.create('web')
        session.late_client_results = ['page_click（call_c）超时之后浏览器才回报完成：已点']
        first = system.loop._budget_note(session,1)
        second = system.loop._budget_note(session,2)
        return first,second

    first,second = asyncio.run(scenario())
    assert first.startswith('\n\n[本轮已用工具 1/2 回]')
    assert '[迟到的结果] page_click（call_c）超时之后浏览器才回报完成：已点' in first
    assert second == '\n\n[本轮已用工具 2/2 回]'


# 系统提示里写出具体上限，和用量行对得上
def test_boundary_prompt_states_limits(make_system):
    system,_ = make_system([text_reply('好')])
    prompt = system.agents.agents['web'].system_prompt
    assert '最多调用 2 回工具' in prompt and '秒为限' in prompt
    assert '{max_toolcalls}' not in prompt


# report_issue 只写 trace，不改对话以外的任何东西
def test_report_issue_goes_to_trace(make_system):
    from tool import tool as global_tool
    system,_ = make_system([text_reply('好')])

    async def scenario():
        session = await system.sessions.create('web')
        tcr = await global_tool.match_tool(
            _call('report_issue',{'kind':'cannot_find','detail':'用户要考勤的验收清单，outline 里没有这一节'}),
            tool_autho=['basic_tool'],session=session,agent=session.agent,
        )
        return session,tcr

    session,tcr = asyncio.run(scenario())
    assert tcr.tool_call_state == 'success' and '已记录' in tcr.tool_call_result['content']
    issues = [line for line in _trace_lines(session) if line.get('trace_type') == 'issue']
    assert len(issues) == 1
    assert issues[0]['trace_detail'] == {'kind':'cannot_find','detail':'用户要考勤的验收清单，outline 里没有这一节'}


# MCP 远端什么都没返回：明说，不回空串
def test_mcp_empty_result_is_explicit():
    empty = SimpleNamespace(content=[],structuredContent=None,isError=False)
    assert render_result(empty) == '（工具执行成功，但没有返回任何内容）'


# 没连上的 MCP 服务写进系统提示
def test_mcp_down_is_stated_in_prompt(make_system):
    system,_ = make_system([text_reply('好')])
    agent = system.agents.agents['web']
    assert '暂时不可用' not in system.prompt.build_prompt(agent)
    system.mcp.status['site'] = {'state':'error','tools':0,'error':'connect timeout'}
    assert 'site 这次没有连上' in system.prompt.build_prompt(agent)


# 超时摘掉的浏览器调用，结果后来才送到：记下来留给下一次请求
def test_late_client_result_is_kept(server):
    base,system,fake = server
    session_id = httpx.post(f'{base}/api/sessions',json={'client_tools':PAGE_TOOLS}).json()['session_id']
    session = system.sessions.get(session_id)
    executor = session.client_tools.attach_executor()
    session.client_tools.expired['call_c'] = 'page_click'

    r = httpx.post(f'{base}/api/sessions/{session_id}/tool_results',json={'executor':executor,'tool_call_id':'call_c','content':'已点'})
    assert r.status_code == 404
    assert session.late_client_results == ['page_click（call_c）超时之后浏览器才回报完成：已点']
    assert 'call_c' not in session.client_tools.expired

    # 不是这场对话超时摘掉的调用：只进 trace，不告诉模型
    httpx.post(f'{base}/api/sessions/{session_id}/tool_results',json={'executor':executor,'tool_call_id':'forged','content':'x'})
    assert len(session.late_client_results) == 1
