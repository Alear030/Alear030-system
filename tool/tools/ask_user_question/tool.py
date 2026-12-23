import json

from pathlib import Path
from time import perf_counter

from config import USER_INTERACTION_TIMEOUT_SECONDS
from tool import ToolCallResult,tool


tool_prompt_file = Path(__file__).parent/'tool_prompt.md'
tool_prompt = tool_prompt_file.read_text(encoding='utf-8').strip() if tool_prompt_file.exists() else ''

QUESTION_PARAMETERS = {
    'type':'object',
    'properties':{
        'question_info':{
            'type':'array',
            'description':'问题列表（单题也用数组包起来）。每项包含 header、question、options，以及可选的 multi-option。',
            'items':{
                'type':'object',
                'properties':{
                    'header':{'type':'string','description':'顶部标签短标题，2-8字'},
                    'question':{'type':'string','description':'本题完整题干，写清分歧与影响'},
                    'multi-option':{'type':'boolean','description':'true 为多选，缺省或 false 为单选'},
                    'options':{
                        'type':'array',
                        'description':'可选项列表（2-4项），界面会自动附带自行输入行',
                        'items':{
                            'type':'object',
                            'properties':{
                                'label':{'type':'string','description':'选项标题'},
                                'description':{'type':'string','description':'选项取舍或适用条件说明'},
                            },
                            'required':['label'],
                        },
                    },
                },
                'required':['header','question','options'],
            },
        },
    },
    'required':['question_info'],
}


def _error_tcr(tcr:ToolCallResult,error_key:str,message:str)->ToolCallResult:
    error = {'error':error_key,'message':message}
    return ToolCallResult(
        tool_call_id=tcr.tool_call_id,
        tool_call_name=tcr.tool_call_name,
        tool_call_state='error',
        tool_call_error=error,
        tool_call_result={'role':'tool','tool_call_id':tcr.tool_call_id,'content':json.dumps(error,ensure_ascii=False)},
    )


# 校验 question_info：与原版 Alear030 一致，先挡掉缺字段或错类型，避免把坏题目推给前端
def _question_check(question_info)->tuple[str,str]|None:
    if not isinstance(question_info,list) or not question_info:
        return 'invalid_question_info','question_info 必须是非空列表。'

    for index,item in enumerate(question_info):
        if not isinstance(item,dict):
            return 'invalid_question_item',f'第{index+1}项必须是对象。'
        if not isinstance(item.get('question'),str) or not item['question'].strip():
            return 'invalid_question_text',f'第{index+1}项 question 必须是非空字符串。'
        if not isinstance(item.get('header'),str) or not item['header'].strip():
            return 'invalid_question_header',f'第{index+1}项 header 必须是非空字符串。'
        if 'multi-option' in item and not isinstance(item.get('multi-option'),bool):
            return 'invalid_question_multi_option',f'第{index+1}项 multi-option 必须是布尔值。'
        if 'user_input' in item and not isinstance(item.get('user_input'),bool):
            return 'invalid_question_user_input',f'第{index+1}项 user_input 必须是布尔值。'

        options = item.get('options')
        if not isinstance(options,list) or not options:
            return 'invalid_question_options',f'第{index+1}项必须提供非空 options 列表。'
        for option in options:
            if not isinstance(option,dict) or not isinstance(option.get('label'),str) or not option['label'].strip():
                return 'invalid_question_options',f'第{index+1}项 options 中每项都必须包含非空字符串 label。'
            if 'description' in option and option['description'] is not None and not isinstance(option['description'],str):
                return 'invalid_question_options',f'第{index+1}项 options 中 description 必须是字符串。'
            if 'value' in option and option['value'] is not None and not isinstance(option['value'],str):
                return 'invalid_question_options',f'第{index+1}项 options 中 value 必须是字符串。'

    return None


@tool.tool_register(
    tool_name='ask_user_question',
    tool_desc='当任务缺少会实质改变后续路径的用户目标、偏好、边界或取舍时，向用户发起一个或多个问题并等待结构化回答。',
    tool_prompt=tool_prompt,
    tool_enabled=True,
    tool_autho='interaction_tool',
    tool_parameters=QUESTION_PARAMETERS,
    tool_scope_ok=True,
    tool_timeout=USER_INTERACTION_TIMEOUT_SECONDS,
)
async def ask_user_question(arguments:dict,runtime=None):
    tcr = getattr(runtime,'tcr',None) or ToolCallResult(tool_call_name='ask_user_question')
    question_info = arguments.get('question_info')
    invalid = _question_check(question_info)
    if invalid:
        return _error_tcr(tcr,*invalid)

    session = getattr(runtime,'session',None)
    if session is None:
        return _error_tcr(tcr,'no_session','缺少对话上下文，无法向用户发起提问。')

    # 等待人读题、思考、点击的时间不算进本轮主动执行软上限（TURN_SOFT_SECONDS）
    wait_start = perf_counter()
    try:
        raw = await session.client_tools.forward({'question_info':question_info},runtime=runtime)
    finally:
        if session.turn_stats is not None:
            session.turn_stats['user_wait_s'] = session.turn_stats.get('user_wait_s',0.0)+(perf_counter()-wait_start)

    if isinstance(raw,ToolCallResult):
        return raw

    try:
        parsed = json.loads(raw) if isinstance(raw,str) and raw.strip() else None
    except json.JSONDecodeError:
        parsed = None

    if not parsed or (isinstance(parsed,dict) and parsed.get('cancelled')) or not isinstance(parsed,list):
        return _error_tcr(tcr,'no_answer','用户未回答问题')

    return parsed
