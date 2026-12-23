import asyncio

import pytest

from agent import Agents
from hook import Hooks
from main import build_system
from tool import Tool

from tests.fake_model import FakeModel


WEB_PROFILE = {
    'agent_id':1,
    'agent_name':'web',
    'agent_web':True,
    'agent_level':'medium_level',
    'max_toolcalls':2,
    'agent_tool_autho':{'basic_tool':True,'mcp_tool':True,'browser_tool':True,'command_tool':False},
    'agent_desc':'测试用网页身份',
}


# 测试用的独立工具表：不碰进程级的那份，各个测试之间也互不影响
def make_tool()->Tool:
    tool = Tool()

    @tool.tool_register(tool_name='echo',tool_desc='原样返回一段文字',tool_autho='basic_tool')
    def echo(text:str)->str:
        return f'echo:{text}'

    @tool.tool_register(tool_name='boom',tool_desc='一定会抛异常',tool_autho='basic_tool')
    def boom()->str:
        raise ValueError('炸了')

    @tool.tool_register(tool_name='whoami',tool_desc='返回当前对话编号',tool_autho='basic_tool')
    async def whoami(runtime)->str:
        # 中途让出事件循环，给并发的另一场对话插进来的机会
        await asyncio.sleep(0)
        return runtime.session.session_id

    @tool.tool_register(tool_name='shell',tool_desc='网页身份不该碰到的工具',tool_autho='command_tool')
    def shell(command:str)->str:
        return 'should never run'

    return tool


# 装一套用假模型、临时目录的引擎。script 见 FakeModel
@pytest.fixture
def make_system(tmp_path):
    def _make(script,profile:dict|None=None,tool:Tool|None=None,hooks:Hooks|None=None,mcp_config=None):
        fake = FakeModel(script)
        agents = Agents({'agents':[profile or WEB_PROFILE]},agent_ai=fake)
        # 本机 .env 里配了什么不该影响测试：请求附加项一律清空，要测的地方自己设
        for agent in agents.agents.values():
            agent.model_params = {}
            agent.model_session_header = None
        system = build_system(
            agents=agents,
            tool=tool or make_tool(),
            hooks=hooks or Hooks(),
            session_dir=tmp_path/'session_detail',
            trace_dir=tmp_path/'trace_log',
            # 本机 mcp_client/mcp.json 配了什么也不该影响测试
            mcp_config=mcp_config,
        )
        return system,fake
    return _make


# 把一场对话事件通道里到目前为止的事件全取出来
def drain(sub)->list[dict]:
    events = []
    while not sub.queue.empty():
        events.append(sub.queue.get_nowait())
    return events
