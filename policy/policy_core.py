import asyncio
import inspect
import json
import logging

from dataclasses import dataclass
from time import perf_counter
from typing import Callable

from config import USER_INTERACTION_TIMEOUT_SECONDS
from hook import HookResult,Hooks
from tool import ToolCallResult,ToolRuntime

logger = logging.getLogger('alear030_system.policy')

VALID_ACTIONS = ('allow','deny','ask_user')
ACTION_RANK = {'deny':0,'ask_user':1,'allow':2}

APPROVE_LABEL = '允许执行'
REJECT_LABEL = '拒绝'


# 一条声明式权限策略：不修改 Loop，只挂在 pre_toolUse 钩子上生效。
# pattern 支持三种写法：
#   具体工具名     如 'page_click' / 'mcp__om__create_ticket'
#   前缀通配       如 'mcp__om__*' / 'page_*'
#   全局通配       '*'
@dataclass
class PolicyRule:
    action:str
    pattern:str
    when:Callable[[dict],bool]|None = None
    reason:str = ''
    handler:Callable|None = None
    name:str = ''

    def __post_init__(self):
        if self.action not in VALID_ACTIONS:
            raise ValueError(f'不支持的策略动作 {self.action!r}，只能是 {VALID_ACTIONS}')
        if not isinstance(self.pattern,str) or not self.pattern:
            raise ValueError('策略 pattern 必须是非空字符串')


def allow(pattern:str,*,when:Callable[[dict],bool]|None=None,name:str='')->PolicyRule:
    return PolicyRule(action='allow',pattern=pattern,when=when,name=name)


def deny(pattern:str,*,when:Callable[[dict],bool]|None=None,reason:str='',name:str='')->PolicyRule:
    return PolicyRule(action='deny',pattern=pattern,when=when,reason=reason,name=name)


def ask_user(pattern:str,*,when:Callable[[dict],bool]|None=None,handler:Callable|None=None,reason:str='',name:str='')->PolicyRule:
    return PolicyRule(action='ask_user',pattern=pattern,when=when,handler=handler,reason=reason,name=name)


def allow_all(name:str='allow_all')->PolicyRule:
    return allow('*',name=name)


def deny_all(reason:str='',name:str='deny_all')->PolicyRule:
    return deny('*',reason=reason,name=name)


def mcp_pattern(server_name:str,tool_name:str|None=None)->str:
    if tool_name:
        return f'mcp__{server_name}__{tool_name}'
    return f'mcp__{server_name}__*'


def policies_from_config(raw_list:list[dict]|None)->list[PolicyRule]:
    if not raw_list:
        return []
    rules = []
    for item in raw_list:
        if not isinstance(item,dict):
            raise ValueError(f'policies 每项必须是对象，收到 {type(item).__name__}')
        rules.append(PolicyRule(
            action=str(item.get('action') or ''),
            pattern=str(item.get('pattern') or ''),
            reason=str(item.get('reason') or ''),
            name=str(item.get('name') or ''),
        ))
    return rules


def _pattern_kind(pattern:str)->tuple[int,str]:
    if pattern == '*':
        return 2,''
    if pattern.endswith('*'):
        return 1,pattern[:-1]
    return 0,pattern


def _pattern_matches(pattern:str,tool_name:str)->bool:
    kind,prefix = _pattern_kind(pattern)
    if kind == 2:
        return True
    if kind == 1:
        return tool_name.startswith(prefix)
    return tool_name == prefix


# 9 级优先级（从高到低）：
#   1-3 具体工具：deny > ask_user > allow
#   4-6 前缀通配：deny > ask_user > allow
#   7-9 全局通配：deny > ask_user > allow
def _rule_priority(rule:PolicyRule)->int:
    kind,_ = _pattern_kind(rule.pattern)
    return kind*3+ACTION_RANK[rule.action]


def _when_matches(rule:PolicyRule,tool_args:dict)->bool:
    if rule.when is None:
        return True
    try:
        return bool(rule.when(dict(tool_args)))
    except Exception as ee:
        # 谓词出错一律按命中处理（fail-closed），避免坏掉的防护规则意外放行
        logger.warning('policy_when_error rule=%s pattern=%s error=%s: %s',rule.name or rule.action,rule.pattern,type(ee).__name__,ee)
        return True


def _args_preview(tool_args:dict,limit:int=120)->str:
    if not tool_args:
        return ''
    raw = json.dumps(tool_args,ensure_ascii=False,default=str)
    if len(raw) > limit:
        raw = raw[:limit]+'…'
    return f'\n参数：{raw}'


# 默认审批处理器：直接复用现有的浏览器 ask_user_question 等待通道，不改前端协议。
# 审批等待时长记入 user_wait_s，不消耗 TURN_SOFT_SECONDS。
# 任何异常、超时、无执行端、取消或未明确选「允许执行」，一律返回 False（fail-closed）。
async def browser_approval_handler(session,agent,tool_name:str,tool_args:dict,reason:str='',runtime=None)->bool:
    if session is None or not hasattr(session,'client_tools'):
        return False
    base_id = getattr(getattr(runtime,'tcr',None),'tool_call_id',None) or f'policy_{tool_name}'
    approval_tcr = ToolCallResult(tool_call_id=f'{base_id}__approve',tool_call_name='ask_user_question')
    approval_runtime = ToolRuntime(session=session,agent=agent,tcr=approval_tcr,emit=getattr(runtime,'emit',None))

    prompt_text = f'{reason}（工具：{tool_name}）' if reason else f'允许执行 {tool_name} 吗？'
    prompt_text += _args_preview(tool_args)
    question_info = [{
        'header':'确认操作',
        'question':prompt_text,
        'options':[
            {'label':APPROVE_LABEL,'description':'批准本次操作继续执行'},
            {'label':REJECT_LABEL,'description':'拦截本次操作，不执行'},
        ],
    }]

    wait_start = perf_counter()
    try:
        raw = await asyncio.wait_for(
            session.client_tools.forward({'question_info':question_info},runtime=approval_runtime),
            timeout=USER_INTERACTION_TIMEOUT_SECONDS,
        )
    except Exception as ee:
        logger.warning('policy_approval_error tool=%s error=%s: %s',tool_name,type(ee).__name__,ee)
        return False
    finally:
        if getattr(session,'turn_stats',None) is not None:
            session.turn_stats['user_wait_s'] = session.turn_stats.get('user_wait_s',0.0)+(perf_counter()-wait_start)

    if isinstance(raw,ToolCallResult):
        return False
    try:
        parsed = json.loads(raw) if isinstance(raw,str) and raw.strip() else None
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed,list) or not parsed:
        return False
    answer = parsed[0].get('answer') if isinstance(parsed[0],dict) else None
    options = answer.get('options') if isinstance(answer,dict) else None
    if not isinstance(options,list) or not options:
        return False
    first = options[0]
    return isinstance(first,dict) and first.get('label') == APPROVE_LABEL


class PolicyEngine:

    def __init__(self,rules:list[PolicyRule]|None=None,default_approval_handler:Callable|None=None):
        self.rules:list[PolicyRule] = list(rules or [])
        self.default_approval_handler:Callable = default_approval_handler or browser_approval_handler

    def evaluate(self,tool_name:str,tool_args:dict|None=None)->PolicyRule|None:
        args = tool_args or {}
        ordered = sorted(enumerate(self.rules),key=lambda pair:(_rule_priority(pair[1]),pair[0]))
        for _,rule in ordered:
            if _pattern_matches(rule.pattern,tool_name) and _when_matches(rule,args):
                return rule
        return None

    async def check(self,session=None,agent=None,tool_name:str='',tool_args:dict|None=None,runtime=None)->HookResult:
        args = tool_args or {}
        rule = self.evaluate(tool_name,args)
        if rule is None or rule.action == 'allow':
            return HookResult(block=False)
        if rule.action == 'deny':
            return HookResult(block=True,block_reason=rule.reason or f'策略禁止执行工具 {tool_name}')

        handler = rule.handler or self.default_approval_handler
        try:
            approved = handler(session=session,agent=agent,tool_name=tool_name,tool_args=dict(args),reason=rule.reason,runtime=runtime)
            if inspect.isawaitable(approved):
                approved = await approved
        except Exception as ee:
            logger.warning('policy_handler_error tool=%s rule=%s error=%s: %s',tool_name,rule.name or rule.pattern,type(ee).__name__,ee)
            return HookResult(block=True,block_reason=rule.reason or f'审批执行出错，已拒绝调用 {tool_name}')
        if not approved:
            return HookResult(block=True,block_reason=rule.reason or f'用户未批准执行工具 {tool_name}')
        return HookResult(block=False)

    def install(self,hooks:Hooks,order:int=-100):
        @hooks.register(hook_point='pre_toolUse',order=order)
        async def _enforce_policy(session=None,agent=None,tool_name:str='',tool_args:dict|None=None,runtime=None,**kwargs):
            return await self.check(session=session,agent=agent,tool_name=tool_name,tool_args=tool_args,runtime=runtime)
        return _enforce_policy
