# 模型调用的重试：上游偶尔连断，SDK 要多试几次再放弃；请求本身有错（400）不重试；流开始后不重试由 SDK 保证
import asyncio

import httpx
import pytest
from openai import AsyncOpenAI,BadRequestError

import agent.agent_core as agent_core
from agent import Agent
from config import MODEL_MAX_RETRIES
from tests.conftest import WEB_PROFILE


OK_BODY = {'id':'x','object':'chat.completion','created':0,'model':'m',
           'choices':[{'index':0,'message':{'role':'assistant','content':'好'},'finish_reason':'stop'}]}


def make_client(transport)->AsyncOpenAI:
    client = AsyncOpenAI(base_url='http://model.test/v1',api_key='k',max_retries=MODEL_MAX_RETRIES,
                         http_client=httpx.AsyncClient(transport=transport))
    client._calculate_retry_timeout = lambda *a,**k: 0  # 测试里不真等退避
    return client


def test_retry_count_is_at_least_four():
    assert MODEL_MAX_RETRIES >= 4


def test_agent_client_uses_configured_retries(monkeypatch):
    monkeypatch.setitem(agent_core.MODEL_LEVEL,'medium_level',{'base_url':'http://model.test/v1','api_key':'k','model_name':'m'})
    agent = Agent(agent_profile=WEB_PROFILE)
    assert agent.agent_ai.max_retries == MODEL_MAX_RETRIES


def test_connection_errors_then_success():
    calls = {'n':0}
    def handler(request):
        calls['n'] += 1
        if calls['n'] <= 3:
            raise httpx.ConnectError('connection reset')
        return httpx.Response(200,json=OK_BODY)
    client = make_client(httpx.MockTransport(handler))
    r = asyncio.run(client.chat.completions.create(model='m',messages=[{'role':'user','content':'hi'}]))
    assert r.choices[0].message.content == '好'
    assert calls['n'] == 4


def test_rate_limit_and_5xx_are_retried():
    codes = iter([429,503,502])
    calls = {'n':0}
    def handler(request):
        calls['n'] += 1
        code = next(codes,200)
        return httpx.Response(code,json=OK_BODY if code == 200 else {'error':{'message':'busy'}})
    client = make_client(httpx.MockTransport(handler))
    asyncio.run(client.chat.completions.create(model='m',messages=[{'role':'user','content':'hi'}]))
    assert calls['n'] == 4


def test_bad_request_not_retried():
    calls = {'n':0}
    def handler(request):
        calls['n'] += 1
        return httpx.Response(400,json={'error':{'message':'bad'}})
    client = make_client(httpx.MockTransport(handler))
    with pytest.raises(BadRequestError):
        asyncio.run(client.chat.completions.create(model='m',messages=[{'role':'user','content':'hi'}]))
    assert calls['n'] == 1
