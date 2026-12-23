"""假的模型客户端：长得像 AsyncOpenAI，但回什么由测试脚本定，不联网。

循环只认两件事：`agent_ai.chat.completions.create(**params)` 是个 async 调用，
返回值能 `async for` 出一个个 chunk。chunk 的字段形状照 OpenAI 流式接口来。
"""
import asyncio
import copy
import json

from types import SimpleNamespace


def _chunk(delta=None,finish_reason=None,usage=None):
    choices = [] if delta is None and finish_reason is None else [SimpleNamespace(delta=delta,finish_reason=finish_reason)]
    return SimpleNamespace(choices=choices,usage=usage)


def _delta(content=None,reasoning_content=None,tool_calls=None):
    return SimpleNamespace(content=content,reasoning_content=reasoning_content,tool_calls=tool_calls)


def _pieces(text:str,size:int=3)->list[str]:
    return [text[i:i+size] for i in range(0,len(text),size)]


USAGE = {'prompt_tokens':10,'completion_tokens':5,'total_tokens':15}


# 一次纯文字回复：思考和正文都切成小片发，验证循环会把它们拼回来
def text_reply(content:str,reasoning:str='',usage:dict|None=None)->list:
    chunks = [_chunk(_delta(reasoning_content=piece)) for piece in _pieces(reasoning)]
    chunks += [_chunk(_delta(content=piece)) for piece in _pieces(content)]
    chunks.append(_chunk(_delta(),finish_reason='stop'))
    chunks.append(_chunk(usage=USAGE if usage is None else usage))
    return chunks


# 一次带工具调用的回复。calls: [(调用编号, 工具名, 参数 dict 或原始字符串)]
# 参数 JSON 切成小片、多个调用交错着发——真实接口就是这么到的
def tool_reply(calls:list,reasoning:str='',content:str='',usage:dict|None=None)->list:
    chunks = [_chunk(_delta(reasoning_content=piece)) for piece in _pieces(reasoning)]
    chunks += [_chunk(_delta(content=piece)) for piece in _pieces(content)]

    arg_pieces = []
    for index,(call_id,name,arguments) in enumerate(calls):
        raw = arguments if isinstance(arguments,str) else json.dumps(arguments,ensure_ascii=False)
        # 首片带 id 和工具名
        chunks.append(_chunk(_delta(tool_calls=[SimpleNamespace(index=index,id=call_id,function=SimpleNamespace(name=name,arguments=''))])))
        arg_pieces.append(_pieces(raw,size=5))

    for round_index in range(max((len(p) for p in arg_pieces),default=0)):
        for index,pieces in enumerate(arg_pieces):
            if round_index < len(pieces):
                chunks.append(_chunk(_delta(tool_calls=[SimpleNamespace(index=index,id=None,function=SimpleNamespace(name=None,arguments=pieces[round_index]))])))

    chunks.append(_chunk(_delta(),finish_reason='tool_calls'))
    chunks.append(_chunk(usage=USAGE if usage is None else usage))
    return chunks


# 发到一半断流
class BrokenStream(Exception):
    pass

def broken_reply(content:str)->list:
    return [_chunk(_delta(content=piece)) for piece in _pieces(content)]+[BrokenStream('连接中断')]


class FakeModel:
    """script 是一个列表，每次模型调用按顺序取一项：
       - chunk 列表：当作这次调用的流
       - Exception：建连阶段就失败
       - 可调用对象：收这次请求的 params，返回 chunk 列表（回复要依赖请求内容时用）
    也可以直接给一个可调用对象，每次调用都问它。
    """

    def __init__(self,script):
        self.script = script if callable(script) else list(script)
        # 每次调用收到的请求参数，测试用它检查「模型到底看到了什么」
        self.calls:list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self,**params):
        self.calls.append(copy.deepcopy(params))
        step = self.script if callable(self.script) else self.script.pop(0)
        if callable(step):
            step = step(params)
        if isinstance(step,Exception):
            raise step
        return self._stream(step)

    async def _stream(self,chunks):
        for chunk in chunks:
            # 每个分片之间让出一次事件循环：多场对话并发时才会真的交错
            await asyncio.sleep(0)
            if isinstance(chunk,Exception):
                raise chunk
            yield chunk
