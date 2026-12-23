from pathlib import Path

from config import TURN_SOFT_SECONDS,MAX_TOOLCALLS
from prompt import prompt

PROMPT_FILE = Path(__file__).parent/'boundary_prompt.md'


# 工作边界：只说明这个环境是怎么运转的（能力从哪来、预算在哪、失败长什么样），
# 预算写具体数字：模型看得见上限和已用量，才能自己安排查多少、什么时候收（与 loop 每回附的用量行配套）
# 不写「用户说 X 就做 Y」——查什么、做什么、何时结束都留给模型判断
@prompt.register_prompt(prompt_name='boundary_prompt',order=20,type='static')
def build(agent)->str:
    text = PROMPT_FILE.read_text(encoding='utf-8').strip()
    return text.replace('{max_toolcalls}',str(getattr(agent,'max_toolcalls',None) or MAX_TOOLCALLS)).replace('{turn_seconds}',str(TURN_SOFT_SECONDS))
