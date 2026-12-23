import yaml

from pathlib import Path
from openai import AsyncOpenAI

from config import MAX_TOOLCALLS,MODEL_LEVEL,MODEL_PARAMS,MODEL_SESSION_HEADER,MODEL_TIMEOUT_SECONDS,MODEL_MAX_RETRIES


# 一个身份的档案：是谁、用哪个模型、能碰哪些工具类别。
# 只有配置，没有任何一场对话的状态——Alear030 里挂在 agent 身上的 message_list、tool_list、match_tool
# 都不在这里：消息列表归每场对话的 Session，工具表每次调模型前按授权现取。
# 所以一个 Agent 对象可以被同一进程里的很多场对话同时引用
class Agent:

    def __init__(self,agent_profile:dict,agent_ai=None):
        # 基础信息
        self.agent_id:int = agent_profile.get('agent_id')
        self.agent_name:str = agent_profile['agent_name']
        self.agent_level:str = agent_profile.get('agent_level','medium_level')
        self.agent_desc:str = agent_profile.get('agent_desc','')
        # 网页出口能不能用这个身份开对话
        self.agent_web:bool = bool(agent_profile.get('agent_web',False))

        # 工具授权与预算
        self.tool_autho:list[str] = [key for key,value in (agent_profile.get('agent_tool_autho') or {}).items() if value]
        self.max_toolcalls:int = int(agent_profile.get('max_toolcalls') or MAX_TOOLCALLS)

        # 模型：agent_ai 可以从外面传入（测试用假模型），不传就按档位建客户端
        model = MODEL_LEVEL[self.agent_level]
        self.model_name:str = model['model_name']
        # 每次请求附带的额外参数，以及（渠道要求时）放对话编号的请求头名
        self.model_params:dict = dict(MODEL_PARAMS)
        self.model_session_header:str|None = MODEL_SESSION_HEADER
        if agent_ai is not None:
            self.agent_ai = agent_ai
        else:
            if not (model['base_url'] and model['api_key'] and model['model_name']):
                raise RuntimeError(
                    f'身份 {self.agent_name} 用的档位 {self.agent_level} 没有配好模型：'
                    '请在 .env 里填 MODEL_BASE、MODEL_NAME、MODEL_KEY（见 .env.example）'
                )
            self.agent_ai = AsyncOpenAI(
                base_url=model['base_url'],
                api_key=model['api_key'],
                timeout=MODEL_TIMEOUT_SECONDS,
                max_retries=MODEL_MAX_RETRIES,
            )

        # 系统提示：装配时由 prompt.build_prompt(agent) 拼好填进来，每场新对话拿它当第一条消息
        self.system_prompt:str = ''


class Agents:

    def __init__(self,agents_yaml:dict,agent_ai=None):
        self.agents:dict[str,Agent] = {}
        for profile in agents_yaml['agents']:
            self.agents[profile['agent_name']] = Agent(agent_profile=profile,agent_ai=agent_ai)

    @classmethod
    def from_file(cls,agents_file:Path,agent_ai=None):
        return cls(agents_yaml=yaml.safe_load(Path(agents_file).read_text(encoding='utf-8')),agent_ai=agent_ai)

    def get(self,agent_name:str)->Agent|None:
        return self.agents.get(agent_name)

    def __getitem__(self,key:str)->Agent:
        return self.agents[key]
