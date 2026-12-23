"""会话级 token / 调用预算、BudgetScope、显式 StopReason。"""
import asyncio
import json

from starlette.testclient import TestClient

from session.budget import BudgetScope,StopReason,extract_usage
from tests.conftest import WEB_PROFILE
from tests.fake_model import text_reply,tool_reply
from tests.test_loop import _trace_lines
from web import create_app


def test_extract_usage_openai_deepseek_gemini():
    # OpenAI：prompt_tokens 含 cached_tokens，completion_tokens 含 reasoning_tokens
    oa = extract_usage({
        'prompt_tokens':100,
        'prompt_tokens_details':{'cached_tokens':60},
        'completion_tokens':50,
        'completion_tokens_details':{'reasoning_tokens':30},
    })
    assert oa == {'prompt_tokens':100,'cached_tokens':60,'net_input_tokens':40,'output_tokens':50,'thinking_tokens':30,'total_tokens':90}

    # DeepSeek：prompt_cache_hit_tokens
    ds = extract_usage({'prompt_tokens':120,'prompt_cache_hit_tokens':100,'completion_tokens':10})
    assert ds['net_input_tokens'] == 20 and ds['output_tokens'] == 10 and ds['total_tokens'] == 30

    # Gemini：candidates_token_count 不含 thoughts_token_count，需要相加
    gm = extract_usage({
        'prompt_token_count':80,
        'cached_content_token_count':30,
        'candidates_token_count':20,
        'thoughts_token_count':15,
    })
    assert gm == {'prompt_tokens':80,'cached_tokens':30,'net_input_tokens':50,'output_tokens':35,'thinking_tokens':15,'total_tokens':85}


def test_max_model_calls_and_http_exposure(make_system):
    profile = {**WEB_PROFILE,'budget':{'max_model_calls':2}}
    system,_ = make_system([text_reply('一'),text_reply('二'),text_reply('三')],profile=profile)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'第一轮')
        await system.loop.run_loop(session,'第二轮')
        await system.loop.run_loop(session,'第三轮')
        return session

    session = asyncio.run(scenario())
    assert session.last_stop_reason == StopReason.MAX_MODEL_CALLS.value
    summaries = [t['trace_detail'] for t in _trace_lines(session) if t['trace_type'] == 'turn_summary']
    assert [s['stop_reason'] for s in summaries] == ['normal','normal','max_model_calls_exceeded']

    with TestClient(create_app(system,shared_key='')) as client:
        info = client.get(f'/api/sessions/{session.session_id}').json()
        assert info['last_stop_reason'] == 'max_model_calls_exceeded'
        assert info['usage']['model_calls'] == 2


def test_max_tool_calls_budget(make_system):
    profile = {**WEB_PROFILE,'max_toolcalls':5,'budget':{'max_tool_calls':1}}
    system,_ = make_system([
        tool_reply([('c1','echo',{'text':'ok'})]),
        tool_reply([('c2','echo',{'text':'blocked'})]),
        text_reply('收尾'),
    ],profile=profile)

    async def scenario():
        session = await system.sessions.create('web')
        res = await system.loop.run_loop(session,'查两次')
        return session,res

    session,res = asyncio.run(scenario())
    assert res == '收尾'
    assert session.last_stop_reason == StopReason.MAX_TOOL_CALLS.value
    receipt = json.loads([m for m in session.message_list if m['role'] == 'tool'][-1]['content'])
    assert receipt['error'] == 'session_tool_budget_exhausted'


def test_cached_tokens_excluded_from_input_budget(make_system):
    # 首轮未缓存系统提示估算约 242 token；设为 300 远小于 prompt_tokens=1000，
    # 若 cached_tokens 没被扣除，第 1 轮返回后累计 1000 就会拦下第 2 轮；扣除后净输入每轮仅 50
    cached_usage = {'prompt_tokens':1000,'prompt_tokens_details':{'cached_tokens':950},'completion_tokens':5}
    profile = {**WEB_PROFILE,'budget':{'max_input_tokens':300}}
    system,fake = make_system([
        text_reply('一',usage=cached_usage),
        text_reply('二',usage=cached_usage),
        text_reply('三',usage=cached_usage),
    ],profile=profile)

    async def scenario():
        session = await system.sessions.create('web')
        await system.loop.run_loop(session,'a')
        await system.loop.run_loop(session,'b')
        return session

    session = asyncio.run(scenario())
    assert session.last_stop_reason == StopReason.NORMAL.value
    assert session.budget.totals['net_input_tokens'] == 100
    assert session.budget.totals['cached_tokens'] == 1900

    # 发请求前的预估拦截：未缓存提示词超上限时，一次模型请求都不会发出去
    p_tight = {**WEB_PROFILE,'budget':{'max_input_tokens':120}}
    s_tight,f_tight = make_system([text_reply('不该调到')],profile=p_tight)
    s_res = asyncio.run(s_tight.sessions.create('web'))
    asyncio.run(s_tight.loop.run_loop(s_res,'a'))
    assert s_res.last_stop_reason == StopReason.MAX_INPUT_TOKENS.value
    assert len(f_tight.calls) == 0


def test_max_output_and_total_tokens_budget(make_system):
    # 输出含思考 token
    p_out = {**WEB_PROFILE,'budget':{'max_output_tokens':40}}
    s_out,_ = make_system([
        text_reply('一',usage={'prompt_tokens':10,'completion_tokens':45,'completion_tokens_details':{'reasoning_tokens':30}}),
        text_reply('不该调到'),
    ],profile=p_out)

    p_tot = {**WEB_PROFILE,'budget':{'max_total_tokens':50}}
    s_tot,_ = make_system([
        text_reply('一',usage={'prompt_tokens':30,'completion_tokens':25}),
        text_reply('不该调到'),
    ],profile=p_tot)

    async def scenario():
        a = await s_out.sessions.create('web')
        await s_out.loop.run_loop(a,'1')
        await s_out.loop.run_loop(a,'2')
        b = await s_tot.sessions.create('web')
        await s_tot.loop.run_loop(b,'1')
        await s_tot.loop.run_loop(b,'2')
        return a,b

    a,b = asyncio.run(scenario())
    assert a.last_stop_reason == StopReason.MAX_OUTPUT_TOKENS.value
    assert b.last_stop_reason == StopReason.MAX_TOTAL_TOKENS.value


def test_budget_scope_lifetime_vs_forward_looking(make_system):
    p_life = {**WEB_PROFILE,'budget':{'scope':BudgetScope.LIFETIME.value,'max_model_calls':2}}
    p_fwd = {**WEB_PROFILE,'budget':{'scope':BudgetScope.FORWARD_LOOKING.value,'max_model_calls':2}}
    sys_life,_ = make_system([text_reply('1'),text_reply('2'),text_reply('3')],profile=p_life)
    sys_fwd,_ = make_system([text_reply('1'),text_reply('2'),text_reply('3')],profile=p_fwd)

    async def scenario():
        s1 = await sys_life.sessions.create('web')
        await sys_life.loop.run_loop(s1,'a')
        sid1 = s1.session_id
        sys_life.sessions.sessions.pop(sid1)
        r1 = sys_life.sessions.get(sid1)
        await sys_life.loop.run_loop(r1,'b')
        await sys_life.loop.run_loop(r1,'c')

        s2 = await sys_fwd.sessions.create('web')
        await sys_fwd.loop.run_loop(s2,'a')
        sid2 = s2.session_id
        sys_fwd.sessions.sessions.pop(sid2)
        r2 = sys_fwd.sessions.get(sid2)
        await sys_fwd.loop.run_loop(r2,'b')
        await sys_fwd.loop.run_loop(r2,'c')
        return r1,r2

    r1,r2 = asyncio.run(scenario())
    # LIFETIME 累计 2 次后拦下第 3 次
    assert r1.last_stop_reason == StopReason.MAX_MODEL_CALLS.value
    assert r1.budget.totals['model_calls'] == 2
    # FORWARD_LOOKING 恢复后重置基线，允许再跑满 2 次
    assert r2.last_stop_reason == StopReason.NORMAL.value
    assert r2.budget.totals['model_calls'] == 3
