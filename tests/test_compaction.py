"""无记忆依赖的上下文压缩：触发、不拆工具对、钩子/事件/trace、落盘恢复、摘要失败降级。"""
import asyncio
import json

from hook import Hooks
from session.compaction import split_for_compaction
from tests.conftest import WEB_PROFILE,drain
from tests.fake_model import BrokenStream,text_reply,tool_reply
from tests.test_loop import _trace_lines


def test_split_preserves_tool_pairs_and_recent_turns():
    records = [
        {'message':{'role':'system','content':'sys'}},
        {'message':{'role':'user','content':'u1'}},
        {'message':{'role':'assistant','tool_calls':[{'id':'t1'}]}},
        {'message':{'role':'tool','tool_call_id':'t1','content':'r1'}},
        {'message':{'role':'assistant','content':'a1'}},
        {'message':{'role':'user','content':'u2'}},
        {'message':{'role':'assistant','content':'a2'}},
        {'message':{'role':'user','content':'u3'}},
        {'message':{'role':'assistant','content':'a3'}},
    ]
    to_compact,keep_from = split_for_compaction(records,keep_recent_turns=2)
    assert keep_from == 5
    assert records[keep_from]['message']['content'] == 'u2'
    assert [r['message']['role'] for r in to_compact] == ['user','assistant','tool','assistant']
    # 不超过保留轮数时不切分
    assert split_for_compaction(records[:7],keep_recent_turns=2) is None


def test_compaction_triggers_persists_restores_and_hooks(make_system):
    hooks = Hooks()
    hook_calls = []

    @hooks.register(hook_point='on_compaction')
    async def on_compact(session,compacted_count,kept_count,summary,before_tokens,after_tokens):
        hook_calls.append((compacted_count,kept_count,summary,before_tokens,after_tokens))

    profile = {
        **WEB_PROFILE,
        'compaction':{'token_threshold':80,'keep_recent_turns':1},
    }
    big = '这是一段比较长的业务规则说明。'*12
    # 顺序：第1轮答复(含工具)、第2轮答复、第3轮前触发压缩摘要调用、第3轮正式答复
    system,fake = make_system([
        tool_reply([('c1','echo',{'text':'rule'})]),
        text_reply(big),
        text_reply(big),
        text_reply('压缩摘要：已讨论过 rule。'),
        text_reply('第3轮答复'),
    ],profile=profile,hooks=hooks)

    async def scenario():
        session = await system.sessions.create('web')
        session.agent.model_session_header = 'x-test-session'
        sub = session.channel.subscribe()
        await system.loop.run_loop(session,'第1轮问题')
        await system.loop.run_loop(session,'第2轮问题')
        await system.loop.run_loop(session,'第3轮问题')
        events = drain(sub)
        return session,events

    session,events = asyncio.run(scenario())
    # 摘要请求也带会话路由头（如 opencode Go 要求的 x-opencode-session）
    comp_call = next(c for c in fake.calls if c['messages'][0]['role'] == 'system' and '上下文压缩助手' in c['messages'][0]['content'])
    assert comp_call['extra_headers'] == {'x-test-session':session.session_id}
    # 1. 钩子、事件、trace 全触发
    assert len(hook_calls) == 1
    assert '压缩摘要' in hook_calls[0][2]
    assert any(e['event'] == 'ContextCompacted' for e in events)
    comp_trace = [t for t in _trace_lines(session) if t['trace_type'] == 'compaction']
    assert len(comp_trace) == 1

    # 2. message_list 只有 1 条 system（含摘要），并完整保留了第2轮原文 + 第3轮
    assert session.message_list[0]['role'] == 'system'
    assert '# 较早对话摘要' in session.message_list[0]['content']
    assert '压缩摘要：已讨论过 rule。' in session.message_list[0]['content']
    assert [m['role'] for m in session.message_list] == ['system','user','assistant','user','assistant']
    assert session.message_list[1]['content'] == '第2轮问题'
    # 3. records 里全量历史未被销毁
    assert any(r['message'].get('content') == '第1轮问题' for r in session.records)
    # 4. 压缩调用本身没有污染用户侧 model_calls 预算
    assert session.budget.totals['model_calls'] == 4  # 1(tool)+1(a1)+1(a2)+1(a3)，不含摘要调用

    # 5. 落盘恢复后保持压缩视图
    sid = session.session_id
    system.sessions.sessions.pop(sid)
    restored = system.sessions.get(sid)
    assert restored.message_list[0]['role'] == 'system'
    assert '# 较早对话摘要' in restored.message_list[0]['content']
    assert [m['role'] for m in restored.message_list] == ['system','user','assistant','user','assistant']
    assert any(r['message'].get('content') == '第1轮问题' for r in restored.records)


def test_compaction_failure_degrades_gracefully(make_system):
    profile = {
        **WEB_PROFILE,
        'compaction':{'token_threshold':50,'keep_recent_turns':1},
    }
    big = '较长的消息内容。'*15
    system,_ = make_system([
        text_reply(big),
        text_reply(big),
        BrokenStream('摘要接口挂了'),
        text_reply('主流程照常回复'),
    ],profile=profile)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'第一轮')
        await system.loop.run_loop(session,'第二轮')
        res = await system.loop.run_loop(session,'第三轮')
        return session,res

    session,res = asyncio.run(scenario())
    assert res == '主流程照常回复'
    assert session.compaction_summary == ''
    assert session.compacted_before == 1
