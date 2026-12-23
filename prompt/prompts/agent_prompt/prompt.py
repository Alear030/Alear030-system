from pathlib import Path

from prompt import prompt

PROMPT_DIR = Path(__file__).parent


# 身份设定：读 agents/{agent_name}_agent.md，没有这个文件的身份不拼这一块
@prompt.register_prompt(prompt_name='agent_prompt',order=10,type='static')
def build(agent)->str:
    agent_prompt_file = PROMPT_DIR/'agents'/f'{agent.agent_name}_agent.md'
    if not agent_prompt_file.exists():
        return ''
    return agent_prompt_file.read_text(encoding='utf-8').strip()
