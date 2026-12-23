import logging
import sys

from dataclasses import dataclass
from pathlib import Path

# 平铺布局：从别的工作目录启动时也要能 import 到仓库根下的顶层包；须在下方 import 之前
sys.path.insert(0,str(Path(__file__).parent))

from agent import Agents
from hook import Hooks,hooks as global_hooks
from loop import Loop
from mcp_client import McpManager
from prompt import Prompt,prompt as global_prompt
from session import Sessions
from tool import Tool,tool as global_tool

from config import AGENTS_FILE_PATH,MCP_CONFIG_PATH,SESSION_DETAIL_PATH,TRACE_LOG_FILE_PATH,WEB_HOST,WEB_PORT


# 装配好的一整套引擎。
# 前五样是进程级的、所有对话共用：注册表（tool / prompt / hooks）、身份档案（agents）、循环（loop）；
# sessions 是对话容器，每场对话自己的运行状态都在各自的 Session 里
@dataclass
class System:
    tool:Tool
    prompt:Prompt
    hooks:Hooks
    agents:Agents
    loop:Loop
    sessions:Sessions
    mcp:McpManager

    # 受限对话（带访问范围）的系统提示：外部服务说明那一块换成各守范围的服务按这个范围给的说明，其余分块照旧
    async def scoped_prompt(self,agent,scope:str)->str:
        texts = await self.mcp.scoped_instructions(scope)
        return self.prompt.build_prompt(agent,overrides={'mcp_prompt':self.mcp.render_prompt(texts,scoped=True)})


# 组合根：按依赖顺序把各模块接起来。模块之间不互相 import 实例，都在这里碰头。
# 参数都可以从外面换掉——测试用假模型的 agents、临时目录、独立的工具表来装一套不碰真实数据的引擎
def build_system(agents:Agents|None=None,tool:Tool|None=None,prompt:Prompt|None=None,hooks:Hooks|None=None,
                 session_dir:Path|None=None,trace_dir:Path|None=None,mcp_config:Path|None=MCP_CONFIG_PATH)->System:
    tool = tool or global_tool
    prompt = prompt or global_prompt
    hooks = hooks or global_hooks
    agents = agents or Agents.from_file(AGENTS_FILE_PATH)

    # 系统提示按身份各拼一份（MCP 连上后 lifespan 里再拼一次，把服务说明带上）。放在这里而不是 Agent 构造里：分块可能要用到装配期才有的东西
    for agent in agents.agents.values():
        agent.system_prompt = prompt.build_prompt(agent)

    # 按身份把声明式权限策略挂到 pre_toolUse（不进 Loop）；同一个 hooks 实例只注册一次
    if not any(getattr(h.func,'_is_policy_dispatch',False) for h in hooks._hooks.get('pre_toolUse',[])):
        @hooks.register(hook_point='pre_toolUse',order=-100)
        async def _agent_policy_dispatch(session=None,agent=None,tool_name:str='',tool_args:dict|None=None,runtime=None,**kwargs):
            engine = getattr(agent,'policy_engine',None)
            if engine is None:
                return None
            return await engine.check(session=session,agent=agent,tool_name=tool_name,tool_args=tool_args,runtime=runtime)
        _agent_policy_dispatch._is_policy_dispatch = True

    sessions = Sessions(agents=agents,session_dir=session_dir or SESSION_DETAIL_PATH,trace_dir=trace_dir or TRACE_LOG_FILE_PATH,hooks=hooks)
    loop = Loop(tool=tool,hooks=hooks)
    # MCP 只是在这里登记；真正连接要等事件循环起来，在网页出口的 lifespan 里 start()
    mcp = McpManager(tool=tool,config_path=mcp_config)

    # 外部服务自报的使用说明：连上之后才有，所以 lifespan 里连完 MCP 会再拼一次系统提示。
    # 只给能用 mcp_tool 的身份；内容是服务的原话，引擎不加「用户说 X 就做 Y」
    @prompt.register_prompt(prompt_name='mcp_prompt',order=30,type='static',condition=lambda agent:'mcp_tool' in getattr(agent,'tool_autho',[]))
    def mcp_prompt(agent)->str:
        return mcp.render_prompt(mcp.instructions)

    return System(tool=tool,prompt=prompt,hooks=hooks,agents=agents,loop=loop,sessions=sessions,mcp=mcp)


def main():
    import uvicorn

    from web import create_app

    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s')
    system = build_system()
    # timeout_graceful_shutdown：退出时还挂着的事件流连接不会自己断，给几秒就强制收掉
    uvicorn.run(create_app(system),host=WEB_HOST,port=WEB_PORT,log_level='info',timeout_graceful_shutdown=3)


if __name__ == '__main__':
    main()
