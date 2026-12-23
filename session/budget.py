from dataclasses import dataclass
from enum import Enum


# 轮次结束原因：沿用现有 end_reason 取值，补齐预算控制相关的显式停止码
class StopReason(str,Enum):
    NORMAL = 'normal'
    TOOL_LIMIT = 'tool_limit'
    TIME_LIMIT = 'time_limit'
    MAX_MODEL_CALLS = 'max_model_calls_exceeded'
    MAX_TOOL_CALLS = 'max_tool_calls_exceeded'
    MAX_INPUT_TOKENS = 'max_input_tokens_exceeded'
    MAX_OUTPUT_TOKENS = 'max_output_tokens_exceeded'
    MAX_TOTAL_TOKENS = 'max_total_tokens_exceeded'
    CANCELLED = 'cancelled'
    MODEL_ERROR = 'model_error'
    INTERNAL_ERROR = 'internal_error'


# 预算统计窗口：
#   lifetime         按整场对话从头累计（恢复后继续算）
#   forward_looking  恢复会话时以已有累计为基线，只计本次续聊的增量
class BudgetScope(str,Enum):
    LIFETIME = 'lifetime'
    FORWARD_LOOKING = 'forward_looking'


@dataclass
class BudgetConfig:
    scope:str = BudgetScope.LIFETIME.value
    max_model_calls:int|None = None
    max_tool_calls:int|None = None
    max_input_tokens:int|None = None    # 净未命中缓存的输入 token（prompt_tokens - cached_tokens）
    max_output_tokens:int|None = None   # 含思考 token 的输出总量
    max_total_tokens:int|None = None    # net_input + output

    @classmethod
    def from_dict(cls,data:dict|None)->'BudgetConfig|None':
        if not data or not isinstance(data,dict):
            return None
        def _opt_int(key:str)->int|None:
            raw = data.get(key)
            if raw in (None,''):
                return None
            val = int(raw)
            return val if val > 0 else None

        scope_raw = str(data.get('scope') or BudgetScope.LIFETIME.value).strip().lower()
        if scope_raw not in (BudgetScope.LIFETIME.value,BudgetScope.FORWARD_LOOKING.value):
            raise ValueError(f'不支持的 budget.scope：{scope_raw!r}')

        cfg = cls(
            scope=scope_raw,
            max_model_calls=_opt_int('max_model_calls'),
            max_tool_calls=_opt_int('max_tool_calls'),
            max_input_tokens=_opt_int('max_input_tokens'),
            max_output_tokens=_opt_int('max_output_tokens'),
            max_total_tokens=_opt_int('max_total_tokens'),
        )
        if not any((cfg.max_model_calls,cfg.max_tool_calls,cfg.max_input_tokens,cfg.max_output_tokens,cfg.max_total_tokens)):
            return None
        return cfg


TOTAL_KEYS = (
    'model_calls',
    'tool_calls',
    'prompt_tokens',
    'cached_tokens',
    'net_input_tokens',
    'output_tokens',
    'thinking_tokens',
    'total_tokens',
)


def _zero_totals()->dict[str,int]:
    return {k:0 for k in TOTAL_KEYS}


# 统一解析 OpenAI / DeepSeek / Gemini 三种 usage 口径，不重复计数：
#   - 净输入 = prompt_tokens - cached_tokens（避免命中缓存的长对话被误杀）
#   - 输出含思考 token（OpenAI/DeepSeek 的 completion_tokens 已含 reasoning_tokens；
#     Gemini 的 candidates_token_count 不含 thoughts_token_count，需相加）
def extract_usage(usage:dict|None)->dict[str,int]:
    if not isinstance(usage,dict):
        return {
            'prompt_tokens':0,
            'cached_tokens':0,
            'net_input_tokens':0,
            'output_tokens':0,
            'thinking_tokens':0,
            'total_tokens':0,
        }
    prompt_details = usage.get('prompt_tokens_details')
    prompt_tokens = int(usage.get('prompt_tokens') or usage.get('prompt_token_count') or 0)
    cached_tokens = int(
        (prompt_details.get('cached_tokens') if isinstance(prompt_details,dict) else None)
        or usage.get('prompt_cache_hit_tokens')
        or usage.get('cached_content_token_count')
        or 0
    )
    cached_tokens = max(0,min(cached_tokens,prompt_tokens)) if prompt_tokens > 0 else max(0,cached_tokens)
    net_input_tokens = max(0,prompt_tokens-cached_tokens)

    completion_details = usage.get('completion_tokens_details')
    thinking_tokens = int(
        (completion_details.get('reasoning_tokens') if isinstance(completion_details,dict) else None)
        or usage.get('thoughts_token_count')
        or 0
    )
    if 'candidates_token_count' in usage and usage.get('candidates_token_count') is not None:
        output_tokens = max(0,int(usage.get('candidates_token_count') or 0))+max(0,thinking_tokens)
    else:
        output_tokens = max(int(usage.get('completion_tokens') or 0),max(0,thinking_tokens))

    return {
        'prompt_tokens':prompt_tokens,
        'cached_tokens':cached_tokens,
        'net_input_tokens':net_input_tokens,
        'output_tokens':output_tokens,
        'thinking_tokens':max(0,thinking_tokens),
        'total_tokens':net_input_tokens+output_tokens,
    }


class SessionBudget:

    def __init__(self,config:BudgetConfig|None=None):
        self.config:BudgetConfig|None = config
        self.totals:dict[str,int] = _zero_totals()
        self.baseline:dict[str,int] = _zero_totals()
        self.last_prompt_tokens:int = 0
        self.last_cached_tokens:int = 0

    def record_model_call(self,usage:dict|None):
        parsed = extract_usage(usage)
        self.totals['model_calls'] += 1
        for key in ('prompt_tokens','cached_tokens','net_input_tokens','output_tokens','thinking_tokens','total_tokens'):
            self.totals[key] += parsed[key]
        self.last_prompt_tokens = parsed['prompt_tokens']
        self.last_cached_tokens = parsed['cached_tokens']

    def record_tool_call(self,count:int=1):
        self.totals['tool_calls'] += max(0,int(count))

    def load_totals(self,totals:dict|None):
        if not isinstance(totals,dict):
            return
        for key in TOTAL_KEYS:
            if key in totals:
                self.totals[key] = max(0,int(totals[key] or 0))

    def mark_forward_baseline(self):
        self.baseline = dict(self.totals)

    def effective(self)->dict[str,int]:
        if self.config and self.config.scope == BudgetScope.FORWARD_LOOKING.value:
            return {k:max(0,self.totals[k]-self.baseline[k]) for k in TOTAL_KEYS}
        return dict(self.totals)

    def snapshot(self)->dict[str,int]:
        return dict(self.totals)

    def check_before_model(self,estimated_input_tokens:int|None=None)->tuple[str,str]|None:
        cfg = self.config
        if not cfg:
            return None
        eff = self.effective()
        if cfg.max_model_calls is not None and eff['model_calls'] >= cfg.max_model_calls:
            return StopReason.MAX_MODEL_CALLS.value,f'本场对话已达到模型调用上限（{cfg.max_model_calls} 次），请新开对话继续。'
        if cfg.max_input_tokens is not None:
            projected = eff['net_input_tokens']
            if estimated_input_tokens is not None:
                projected += max(0,int(estimated_input_tokens)-self.last_cached_tokens)
            if eff['net_input_tokens'] >= cfg.max_input_tokens or projected > cfg.max_input_tokens:
                return StopReason.MAX_INPUT_TOKENS.value,f'本场对话已达到输入 token 预算上限（{cfg.max_input_tokens}），请新开对话继续。'
        if cfg.max_output_tokens is not None and eff['output_tokens'] >= cfg.max_output_tokens:
            return StopReason.MAX_OUTPUT_TOKENS.value,f'本场对话已达到输出 token 预算上限（{cfg.max_output_tokens}），请新开对话继续。'
        if cfg.max_total_tokens is not None and eff['total_tokens'] >= cfg.max_total_tokens:
            return StopReason.MAX_TOTAL_TOKENS.value,f'本场对话已达到总 token 预算上限（{cfg.max_total_tokens}），请新开对话继续。'
        return None

    def check_before_tool(self,pending_count:int=1)->tuple[str,str]|None:
        cfg = self.config
        if not cfg or cfg.max_tool_calls is None:
            return None
        eff = self.effective()
        if eff['tool_calls'] >= cfg.max_tool_calls or eff['tool_calls']+max(0,pending_count) > cfg.max_tool_calls:
            return StopReason.MAX_TOOL_CALLS.value,f'本场对话已达到工具调用预算上限（{cfg.max_tool_calls} 次），未执行本次调用。'
        return None
