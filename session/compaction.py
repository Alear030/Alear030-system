import json
import logging

from dataclasses import dataclass

logger = logging.getLogger('alear030_system.compaction')

IMAGE_PLACEHOLDER_TOKENS = 500
TRANSCRIPT_TOOL_MAX_CHARS = 800

COMPACTION_SYSTEM_PROMPT = (
    '你是对话上下文压缩助手。请把较早的对话记录压缩成一段简洁、准确的中文累计摘要，供助手继续后续对话使用。'
    '保留关键事实、用户明确要求和已确认的决定、已查到的核心结论、关键编号/路径/名称，以及尚未完成的事项。'
    '不要编造未出现的信息，不要寒暄，直接输出摘要正文。'
)


@dataclass
class CompactionConfig:
    token_threshold:int
    keep_recent_turns:int = 2
    max_summary_chars:int = 3000

    @classmethod
    def from_dict(cls,data:dict|None)->'CompactionConfig|None':
        if not data or not isinstance(data,dict):
            return None
        threshold = int(data.get('token_threshold') or 0)
        if threshold <= 0:
            return None
        keep_recent = max(1,int(data.get('keep_recent_turns') or 2))
        max_chars = max(200,int(data.get('max_summary_chars') or 3000))
        return cls(token_threshold=threshold,keep_recent_turns=keep_recent,max_summary_chars=max_chars)


# 轻量估算 token 数（不引入分词器依赖）：CJK 约 1.5 字/token，其余约 4 字符/token
def estimate_text_tokens(text:str)->int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff' or '\u3000' <= ch <= '\u303f' or '\uff00' <= ch <= '\uffef')
    other = len(text)-cjk
    return max(1,round(cjk/1.5+other/4.0))


def _content_tokens(content)->int:
    if isinstance(content,str):
        return estimate_text_tokens(content)
    if isinstance(content,list):
        total = 0
        for part in content:
            if not isinstance(part,dict):
                continue
            if part.get('type') == 'text':
                total += estimate_text_tokens(part.get('text') or '')
            elif part.get('type') in ('image','image_url'):
                total += IMAGE_PLACEHOLDER_TOKENS
        return total
    return 0


def estimate_messages_tokens(messages:list[dict])->int:
    total = 0
    for msg in messages:
        if not isinstance(msg,dict):
            continue
        total += 4+_content_tokens(msg.get('content'))+IMAGE_PLACEHOLDER_TOKENS*len(msg.get('images') or [])
        if msg.get('reasoning_content'):
            total += estimate_text_tokens(str(msg['reasoning_content']))
        for tc in msg.get('tool_calls') or []:
            fn = tc.get('function') or {}
            total += 8+estimate_text_tokens(str(fn.get('name') or ''))+estimate_text_tokens(str(fn.get('arguments') or ''))
    return total


# 只在完整的 user 消息边界切分：records[0] 永远是系统提示，
# 保留最近 keep_recent_turns 轮（含其下的 assistant(tool_calls) + tool 成对记录），不拆散工具调用协议
def split_for_compaction(records:list[dict],keep_recent_turns:int,start_index:int=1)->tuple[list[dict],int]|None:
    start = max(1,start_index)
    user_indices = [
        idx for idx in range(start,len(records))
        if (records[idx].get('message') or {}).get('role') == 'user'
    ]
    if len(user_indices) <= keep_recent_turns:
        return None
    keep_from = user_indices[-keep_recent_turns]
    to_compact = records[start:keep_from]
    if not to_compact:
        return None
    return to_compact,keep_from


def _clip(text:str,limit:int)->str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit]+f'…（已截断，原长 {len(text)} 字）'


def _message_text(content)->str:
    if isinstance(content,str):
        return content
    if isinstance(content,list):
        parts = []
        for part in content:
            if not isinstance(part,dict):
                continue
            if part.get('type') == 'text' and part.get('text'):
                parts.append(str(part['text']))
            elif part.get('type') in ('image','image_url'):
                parts.append('[图片]')
        return ' '.join(parts)
    return ''


def format_transcript(prior_summary:str,records:list[dict])->str:
    lines = []
    if prior_summary:
        lines.append(f'【已有摘要】\n{prior_summary}')
    lines.append('【待压缩的较早对话】')
    for rec in records:
        msg = rec.get('message') or {}
        role = msg.get('role')
        if role == 'user':
            text = _message_text(msg.get('content'))
            lines.append(f'用户：{text}')
        elif role == 'assistant':
            text = _message_text(msg.get('content'))
            tcs = msg.get('tool_calls') or []
            if tcs:
                names = [((tc.get('function') or {}).get('name') or '?') for tc in tcs]
                tc_desc = f"[调用工具：{', '.join(names)}]"
                lines.append(f'助手：{text} {tc_desc}'.strip() if text else f'助手：{tc_desc}')
            elif text:
                lines.append(f'助手：{text}')
        elif role == 'tool':
            content = _message_text(msg.get('content'))
            lines.append(f'工具返回：{_clip(content,TRANSCRIPT_TOOL_MAX_CHARS)}'+(' [图片]' if msg.get('images') else ''))
    return '\n'.join(lines)


async def _summarize(agent,transcript:str,session_id:str|None=None)->str:
    params = {
        'model':agent.model_name,
        'messages':[
            {'role':'system','content':COMPACTION_SYSTEM_PROMPT},
            {'role':'user','content':transcript},
        ],
        'stream':True,
    }
    if agent.model_params:
        params.update(agent.model_params)
    if getattr(agent,'model_session_header',None) and session_id:
        params['extra_headers'] = {agent.model_session_header:session_id}
    stream = await agent.agent_ai.chat.completions.create(**params)
    parts = []
    async for chunk in stream:
        if not getattr(chunk,'choices',None):
            continue
        delta = getattr(chunk.choices[0],'delta',None)
        if delta is None:
            continue
        content_delta = getattr(delta,'content',None)
        if content_delta:
            parts.append(content_delta)
    return ''.join(parts).strip()


# 独立于个人记忆的上下文压缩：超阈值时折叠较早轮次为累计摘要，保留最近几轮原文。
# 压缩调用不计入用户侧 turn_stats['model_calls']，也不往显示端流式吐出摘要文字；
# 摘要失败时记录告警并返回 False，绝不打断用户的正常回复。
async def compact_session(session,hooks=None)->bool:
    cfg = getattr(session.agent,'compaction_config',None)
    if not cfg or cfg.token_threshold <= 0:
        return False

    est_tokens = estimate_messages_tokens(session.message_list)
    last_prompt = session.budget.last_prompt_tokens if hasattr(session,'budget') else 0
    before_tokens = max(est_tokens,last_prompt)
    if before_tokens < cfg.token_threshold:
        return False

    split = split_for_compaction(session.records,cfg.keep_recent_turns,start_index=session.compacted_before)
    if split is None:
        return False
    to_compact,keep_from = split

    transcript = format_transcript(session.compaction_summary,to_compact)
    try:
        summary = await _summarize(session.agent,transcript,session_id=session.session_id)
    except Exception as ee:
        logger.warning('compaction_failed session=%s error=%s: %s',session.session_id,type(ee).__name__,ee)
        return False
    if not summary:
        logger.warning('compaction_empty session=%s',session.session_id)
        return False

    if len(summary) > cfg.max_summary_chars:
        summary = summary[:cfg.max_summary_chars]+'…'

    compacted_count = len(to_compact)
    kept_count = len(session.records)-keep_from
    session.apply_compaction(summary=summary,kept_from_record=keep_from)
    after_tokens = estimate_messages_tokens(session.message_list)
    if hasattr(session,'budget'):
        session.budget.last_prompt_tokens = after_tokens
        session.budget.last_cached_tokens = 0

    detail = {
        'compacted_count':compacted_count,
        'kept_count':kept_count,
        'kept_from_record':keep_from,
        'before_tokens':before_tokens,
        'after_tokens':after_tokens,
        'summary_chars':len(summary),
    }
    session.trace.trace_record(trace_type='compaction',source='system',loop_round=session.round,trace_detail=detail)
    session.emit('ContextCompacted',detail)
    if hooks:
        await hooks.trigger(
            hook_point='on_compaction',
            session=session,
            compacted_count=compacted_count,
            kept_count=kept_count,
            summary=summary,
            before_tokens=before_tokens,
            after_tokens=after_tokens,
        )
    return True
