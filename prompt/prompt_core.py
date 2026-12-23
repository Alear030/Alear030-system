import logging

logger = logging.getLogger('alear030_system.prompt')


class Prompt:

    def __init__(self):
        self.prompt_list = {}

    # 分块注册：每块是一个收 agent、返回字符串的函数
    # type 目前只有 static（拼进系统提示）。Alear030 的 notification / interrupt（投成 attachment）这里还没有，
    # 字段留着是为了以后加的时候分块写法不变
    def register_prompt(
            self,
            prompt_name:str=None,
            order:int=0,
            condition=None,
            enabled:bool=True,
            type:str='static',
            target:list[str]=None
    ):
        def add_prompt(func):
            self.prompt_list[prompt_name] = {
                'name':prompt_name,
                'order':order,
                'condition':condition,
                'function':func,
                'enabled':enabled,
                'type':type,
                'target':target,
            }
            return func
        return add_prompt

    # 按 order 排序，过滤未启用 / condition 不满足的分块，调用 function(agent) 取内容，非空才拼入。
    # 单块异常只跳过该块：一个坏块不能让整个身份起不来
    # overrides：{分块名: 现成内容}，某场对话要换掉其中一块时用（受限对话的外部服务说明），条件照旧判断
    def build_prompt(self,agent,overrides:dict|None=None)->str:
        parts = []
        for item in sorted(self.prompt_list.values(),key=lambda p:p['order']):
            if not item['enabled'] or item['type'] != 'static':
                continue
            try:
                if item['condition'] and not item['condition'](agent):
                    continue
                content = overrides[item['name']] if overrides and item['name'] in overrides else item['function'](agent)
            except Exception as ee:
                logger.error('prompt_chunk_skip %s: %s: %s',item['name'],type(ee).__name__,ee)
                continue
            if content:
                parts.append(content)
        return '\n\n'.join(parts)


# 进程级注册表：注册的是「有哪些分块」，拼出来的系统提示按身份各一份
prompt = Prompt()
