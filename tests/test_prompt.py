"""提示词分块：按块注册、按顺序拼成系统提示。"""
from types import SimpleNamespace

from prompt import Prompt


def test_blocks_are_joined_in_order():
    prompt = Prompt()

    @prompt.register_prompt(prompt_name='third',order=30)
    def third(agent):
        return '第三块'

    @prompt.register_prompt(prompt_name='first',order=10)
    def first(agent):
        return f'第一块：我是 {agent.agent_name}'

    @prompt.register_prompt(prompt_name='second',order=20)
    def second(agent):
        return '第二块'

    assert prompt.build_prompt(SimpleNamespace(agent_name='web')) == '第一块：我是 web\n\n第二块\n\n第三块'


def test_blocks_can_be_filtered_and_isolated():
    prompt = Prompt()

    @prompt.register_prompt(prompt_name='ok',order=10)
    def ok(agent):
        return '留下的'

    @prompt.register_prompt(prompt_name='disabled',order=20,enabled=False)
    def disabled(agent):
        return '关掉的'

    @prompt.register_prompt(prompt_name='only_admin',order=30,condition=lambda agent:agent.agent_name == 'admin')
    def only_admin(agent):
        return '只给 admin'

    @prompt.register_prompt(prompt_name='empty',order=40)
    def empty(agent):
        return ''

    # 一个坏块只跳过它自己，不让整个身份起不来
    @prompt.register_prompt(prompt_name='broken',order=50)
    def broken(agent):
        raise RuntimeError('读不到文件')

    # 不是 static 的分块不进系统提示
    @prompt.register_prompt(prompt_name='notice',order=60,type='notification')
    def notice(agent):
        return '通知类'

    assert prompt.build_prompt(SimpleNamespace(agent_name='web')) == '留下的'
    assert prompt.build_prompt(SimpleNamespace(agent_name='admin')) == '留下的\n\n只给 admin'


# 仓库里真实注册的分块：网页身份的系统提示 = 身份 + 工作边界，按这个顺序
def test_real_web_agent_prompt():
    from prompt import prompt

    text = prompt.build_prompt(SimpleNamespace(agent_name='web'))
    assert text.index('# 身份') < text.index('# 工作边界')

    # 没有身份文件的 agent 只拿到工作边界
    assert prompt.build_prompt(SimpleNamespace(agent_name='nobody')).startswith('# 工作边界')
