import asyncio
import hashlib
import json
import logging
import time
import traceback

from time import perf_counter

from tool import ToolCallResult,tool_call_event
from session.budget import StopReason
from session.compaction import compact_session,estimate_messages_tokens
from session.session_image import resolve_images,user_content
from config import TURN_SOFT_SECONDS,TRACE_RETURN_MAX_CHARS,ENGINE_VERSION

logger = logging.getLogger('alear030_system.loop')


# 模型接口调用失败（网络、限流、余额不足等），由 run_loop 统一兜底，不炸穿上层
class LoopAPIError(Exception):
    pass


# 会话级预算超限（调用次数 / token 上限），由 run_loop 收口成显式 StopReason
class _BudgetExceeded(Exception):
    def __init__(self,reason:str,message:str):
        super().__init__(message)
        self.reason = reason
        self.message = message


# usage 可能是 SDK 的 pydantic 对象，也可能是 dict（各家渠道不一样），统一成能写进 json 的 dict
def _usage_dict(usage)->dict|None:
    if usage is None:
        return None
    if isinstance(usage,dict):
        return usage
    if hasattr(usage,'model_dump'):
        return usage.model_dump()
    return {'raw':str(usage)}


# 纯 ReAct 推理引擎：调模型 → 有工具调用就执行 → 再调模型；不调工具即本轮结束。
#
# 和 Alear030 的 Loop 最大的不同：这个对象自己不存任何对话状态。
# 那边 Loop 持有 session、stream_id、emit，一台 Loop 绑一场对话；
# 这里整个进程共用一台 Loop，每个方法都把 session 当参数传进来——
# 消息列表、轮次、流计数、trace、事件出口全在 session 身上，所以多场对话可以同时在这台 Loop 里跑
class Loop:

    def __init__(self,tool,hooks=None):
        # 两个进程级注册表：有哪些工具、有哪些钩子
        self.tool = tool
        self.hooks = hooks


    # 统一模型调用：流式收，边收边往外发增量，最后拼回一条完整的 assistant 消息（dict）。
    # 建连失败与流式中途断开都在这里翻译成 LoopAPIError
    # messages 由调用方显式给：首条用户消息在模型成功回复之前不进 session.message_list
    async def _chat(self,session,messages:list,with_tools:bool,stream_key:str)->dict:
        agent = session.agent

        # 消息里的图片只是引用，发出去之前才换成图片本体
        params = {'model':agent.model_name,'messages':resolve_images(messages,session.image_dir),'stream':True,'stream_options':{'include_usage':True}}
        params.update(agent.model_params)
        if agent.model_session_header:
            params['extra_headers'] = {agent.model_session_header:session.session_id}
        # 工具表每次现取：按这个身份的授权过滤，运行时注册/摘除的工具下一次调用就生效
        tools = self.tool.get_tools(agent.tool_autho,extra=session.client_tools.entries(),scoped=bool(session.scope)) if with_tools else []
        if tools:
            params['tools'] = tools
            params['tool_choice'] = 'auto'

        assistant_content = ''
        assistant_reasoning = ''
        assistant_tool_calls = []
        assistant_usage = None
        finish_reason = None
        thinking_open = False

        chat_start = perf_counter()
        first_delta_ms = None

        try:
            stream = await agent.agent_ai.chat.completions.create(**params)

            async for chunk in stream:
                if getattr(chunk,'usage',None):
                    assistant_usage = chunk.usage

                # 部分渠道会夹空 choices 的心跳包
                if not getattr(chunk,'choices',None):
                    continue
                choice = chunk.choices[0]
                delta = getattr(choice,'delta',None)
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
                if delta is None:
                    continue

                # 思考增量：字段名各家不一，DeepSeek 等用 reasoning_content，有的转发渠道用 reasoning
                reasoning_delta = getattr(delta,'reasoning_content',None) or getattr(delta,'reasoning',None)
                content_delta = getattr(delta,'content',None)
                tool_call_deltas = getattr(delta,'tool_calls',None)

                if first_delta_ms is None and (reasoning_delta or content_delta or tool_call_deltas):
                    first_delta_ms = round((perf_counter()-chat_start)*1000,3)

                if reasoning_delta:
                    thinking_open = True
                    assistant_reasoning += reasoning_delta
                    session.emit('AssistantThinking',{'reasoning_delta':reasoning_delta},stream_id=stream_key)

                # 正文或工具调用开始，说明思考已经结束
                if thinking_open and (content_delta or tool_call_deltas):
                    thinking_open = False
                    session.emit('AssistantThinkingStreamEnd',stream_id=stream_key)

                if content_delta:
                    stats = session.turn_stats
                    if stats is not None and stats['first_content_ms'] is None:
                        stats['first_content_ms'] = round((perf_counter()-stats['t0'])*1000)
                    assistant_content += content_delta
                    session.emit('AssistantContent',{'message_delta':content_delta},stream_id=stream_key)

                # 工具调用是分片到的，按 index 拼回完整调用
                for tc in tool_call_deltas or []:
                    # 并行调用时 index 不保证有序，列表不够长先占位
                    while len(assistant_tool_calls) <= tc.index:
                        assistant_tool_calls.append({'id':'','type':'function','function':{'name':'','arguments':''}})
                    # 首片才有 id
                    if getattr(tc,'id',None):
                        assistant_tool_calls[tc.index]['id'] = tc.id
                    function = getattr(tc,'function',None)
                    if function:
                        if getattr(function,'name',None):
                            assistant_tool_calls[tc.index]['function']['name'] += function.name
                        # arguments 是增量，逐片拼回完整 JSON
                        if getattr(function,'arguments',None):
                            assistant_tool_calls[tc.index]['function']['arguments'] += function.arguments

            if thinking_open:
                session.emit('AssistantThinkingStreamEnd',stream_id=stream_key)

        except Exception as ee:
            # 建连失败 / 流式中途断开：同款翻译。已经发出去的增量不回滚，
            # 补一条 StreamEnd 让显示端把这条流收掉，别悬着
            error_text = f'{type(ee).__name__}: {ee}'
            session.emit('StreamEnd',{'error':True},stream_id=stream_key)
            session.trace.trace_record(
                trace_type='model_error',source=agent.agent_name,loop_round=session.round,stream_key=stream_key,
                trace_detail={
                    'error':error_text,
                    'duration_ms':round((perf_counter()-chat_start)*1000,3),
                    # 断流前已经收到的部分留作证据
                    'assistant_reasoning':assistant_reasoning or None,
                    'assistant_content':assistant_content or None,
                }
            )
            raise LoopAPIError(error_text) from ee

        usage = _usage_dict(assistant_usage)
        session.budget.record_model_call(usage)
        # 不带工具的那次调用拿不到工具；真有渠道硬塞了 tool_calls 也不认，否则历史里会留下没有结果的调用
        if not with_tools:
            assistant_tool_calls = []

        session.emit('StreamEnd',{'finish_reason':finish_reason,'usage':usage},stream_id=stream_key)

        # 拼回完整消息，全程用 dict：能直接落盘，也能原样再发给模型
        complete_message = {'role':'assistant','content':assistant_content or (None if assistant_tool_calls else '')}
        # 思考内容留在消息里一起回传：带工具调用的思考模式要求同一轮里把它带回去
        if assistant_reasoning:
            complete_message['reasoning_content'] = assistant_reasoning.rstrip('\n')
        if assistant_tool_calls:
            complete_message['tool_calls'] = assistant_tool_calls

        # 一次调用记一条：思考/正文/工具调用/用量同源同时刻
        # tool_calls 原样存不 parse：arguments 是模型吐的 JSON 字符串，畸形参数本身就是排查要看的证据
        session.trace.trace_record(
            trace_type='assistant_output',source=agent.agent_name,loop_round=session.round,stream_key=stream_key,
            trace_detail={
                'assistant_reasoning':assistant_reasoning or None,
                'assistant_content':assistant_content or None,
                'assistant_toolcalls':assistant_tool_calls or None,
                'assistant_usage':usage,
                'finish_reason':finish_reason,
                'with_tools':bool(tools),
                'message_count':len(messages),
                'first_delta_ms':first_delta_ms,
                'duration_ms':round((perf_counter()-chat_start)*1000,3),
            }
        )
        stats = session.turn_stats
        if stats is not None:
            stats['model_calls'] += 1
            if stats['first_token_ms'] is None and first_delta_ms is not None:
                stats['first_token_ms'] = round((chat_start-stats['t0'])*1000+first_delta_ms)

        return complete_message


    # 发一次模型请求并把结果写回对话。
    # 带 message_content 时是本轮的首次调用：用户消息先只拼进这次请求，模型成功回复后才和回复一起进对话。
    # 这样模型接口失败时对话里不会留下一条没人回答的用户消息，也就不需要事后把它弹掉
    # budget_note 只拼进这次请求、不写进对话：模型每次只看到最新一行用量，历史和落盘保持工具的原样返回
    async def _sent_message_api(self,session,stream_key:str,message_content:str|None=None,source:str='user',budget_note:str|None=None,images:list[str]|None=None)->dict:
        messages = session.message_list
        user_message = None
        if message_content:
            user_message = {'role':'user','content':user_content(message_content,images or [])}
            messages = messages+[user_message]
        elif budget_note and messages and messages[-1].get('role') == 'tool':
            last = messages[-1]
            messages = messages[:-1]+[{**last,'content':(last.get('content') or '')+budget_note}]

        budget_hit = session.budget.check_before_model(estimated_input_tokens=estimate_messages_tokens(messages))
        if budget_hit:
            raise _BudgetExceeded(*budget_hit)

        agent_rq = await self._chat(session,messages=messages,with_tools=True,stream_key=stream_key)

        if user_message:
            session.message_insert(user_message,source=source)
        session.message_insert(agent_rq,source=session.agent.agent_name)
        return agent_rq


    # 往外发一条工具调用状态
    def _emit_tool_update(self,session):
        def emit(content:dict,event:str='AssistantToolCallUpdate'):
            session.emit(event,content)
        return emit


    def _trace_tool_call(self,session,tool_call:dict,tcr:ToolCallResult,duration_ms:float|None):
        session.budget.record_tool_call()
        stats = session.turn_stats
        if stats is not None:
            stats['tool_calls'] += 1
            stats['tools'].append(tcr.tool_call_name)
            if tcr.tool_call_state != 'success':
                stats['tool_errors'] += 1
        returned = tcr.tool_call_result.get('content')
        # 页面观察这类结果可能很长：trace 只留开头，够排查又不把文件撑大（完整内容在对话记录里）
        if isinstance(returned,str) and len(returned) > TRACE_RETURN_MAX_CHARS:
            returned = returned[:TRACE_RETURN_MAX_CHARS]+f'…（共 {len(returned)} 字，trace 只留前 {TRACE_RETURN_MAX_CHARS} 字）'
        # 参数和返回都存原样不 parse：参数不是合法 JSON 的那条路径上，解析一道就把证据抹了
        # 不带 stream_key，靠 tool_call_id 对回 assistant_output 里的 assistant_toolcalls
        session.trace.trace_record(
            trace_type='tool_call',source=session.agent.agent_name,loop_round=session.round,
            trace_detail={
                'tool_call_id':tcr.tool_call_id,
                'tool_call_name':tcr.tool_call_name,
                'tool_call_args':(tool_call.get('function') or {}).get('arguments'),
                'tool_call_state':tcr.tool_call_state,
                'tool_call_error':tcr.tool_call_error or None,
                'tool_call_return':returned,
                **({'tool_call_images':tcr.tool_call_result['images']} if tcr.tool_call_result.get('images') else {}),
                # duration_ms 是 match_tool 整段，tool_func_ms 是工具本体；相减即引擎开销
                'duration_ms':duration_ms,
                'tool_func_ms':tcr.tool_call_duration_ms,
            }
        )


    # 本轮主动执行耗时（秒）：扣除等待用户回答交互工具的时间，避免人读题思考拖超软上限
    def _active_elapsed(self,stats:dict)->float:
        return max(0.0,perf_counter()-stats['t0']-stats.get('user_wait_s',0.0))


    # 这一回的用量行，发请求时附在最后一条工具结果末尾。
    # 上限和已用量直接摆给模型看：不然它只能在撞线后的拒绝回执里才知道时间和次数，
    # 早该收的时候还在开新查询，或者明明有余量却提前收手
    def _budget_note(self,session,tool_round:int)->str:
        note = f'本轮已用工具 {tool_round}/{session.agent.max_toolcalls} 回'
        stats = session.turn_stats
        if stats is not None:
            note += f'，已用时 {round(self._active_elapsed(stats))}/{TURN_SOFT_SECONDS} 秒'
        lines = [f'[{note}]']
        # 之前超时的浏览器调用，结果后来送到了：一并告诉模型，取走即清
        late,session.late_client_results = session.late_client_results,[]
        lines += [f'[迟到的结果] {item}' for item in late]
        return '\n\n'+'\n'.join(lines)


    # 执行一批工具调用：逐个按顺序跑，每个都产生一条 tool 消息写回对话
    async def _tool_calls_api(self,session,tool_calls:list):
        agent = session.agent
        emit = self._emit_tool_update(session)

        # 先把这一批全部报成 waiting，显示端能一次看到模型打算做哪几件事
        for tool_call in tool_calls:
            function = tool_call.get('function') or {}
            waiting = ToolCallResult(tool_call_id=tool_call.get('id') or '',tool_call_name=function.get('name') or '',tool_call_state='waiting')
            emit(content=tool_call_event(waiting,tool_call_args=function.get('arguments') or ''))

        # 浏览器执行的工具（跳转、点击）有先后，必须一个一个来；其余工具（查资料）互不相干，
        # 连着的一段一起跑，省掉排队等待。结果按模型给的顺序写回，对话历史和串行时一样
        client = set(session.client_tools.specs)

        async def run_one(tool_call):
            # 耗时从外面量：match_tool 永不抛异常，成败全收进 tcr
            tool_call_start = perf_counter()
            tcr = await self.tool.match_tool(tool_call,tool_autho=agent.tool_autho,session=session,agent=agent,hooks=self.hooks,emit=emit,
                                             extra_tools=session.client_tools.entries(),scoped=bool(session.scope))
            return tool_call,tcr,round((perf_counter()-tool_call_start)*1000,3)

        # 结果先收齐，再按模型给的顺序写回
        results = []
        batch = []
        async def flush():
            if not batch:
                return
            results.extend(await asyncio.gather(*(run_one(tc) for tc in batch)))
            batch.clear()

        for tool_call in tool_calls:
            name = (tool_call.get('function') or {}).get('name') or ''
            entry = self.tool.tool_list.get(name)
            if name in client or (entry and entry.get('tool_autho') == 'interaction_tool'):
                await flush()
                results.append(await run_one(tool_call))
            else:
                batch.append(tool_call)
        await flush()

        for tool_call,tcr,ms in results:
            self._trace_tool_call(session,tool_call,tcr,duration_ms=ms)
            session.message_insert(tcr.tool_call_result,source='tool')


    # 给还没有结果的工具调用补上回执。协议要求每个 tool_call 都有对应的 tool 消息，
    # 所以「不执行」也要明说，而不是把那条 assistant 消息从历史里删掉
    def _refuse_tool_calls(self,session,tool_calls:list,error_key:str,message:str):
        emit = self._emit_tool_update(session)
        for tool_call in tool_calls:
            tcr = ToolCallResult(tool_call_id=tool_call.get('id') or '',tool_call_name=(tool_call.get('function') or {}).get('name') or '')
            self.tool._error_result(tcr,error_key,message,emit)
            self._trace_tool_call(session,tool_call,tcr,duration_ms=None)
            session.message_insert(tcr.tool_call_result,source='tool')


    # 强制收尾：到工具次数上限时，模型最后要的那批工具不执行，逐个回一条「到上限了、没有执行」，
    # 然后不带 tools 再调一次——模型不是被劝住的，是这次请求里根本没有工具可调，只能用文字收尾。
    # Alear030 的做法是弹掉那条 assistant 消息、再插一条 role=user 的系统提示；
    # 这里改成回执，是为了不改写已经发生的历史，也不让程序的话冒充用户的话
    async def _force_final_reply(self,session,pending_tool_calls:list,reason:str=StopReason.TOOL_LIMIT.value)->str:
        agent = session.agent
        if reason == StopReason.TIME_LIMIT.value:
            notice = f'本轮已用时超过 {TURN_SOFT_SECONDS} 秒，这次调用没有执行。请根据已经拿到的信息直接回复；没做完的告诉用户下一步可以怎么继续。'
            if pending_tool_calls:
                self._refuse_tool_calls(session,pending_tool_calls,'turn_time_exhausted',notice)
        elif reason == StopReason.MAX_TOOL_CALLS.value:
            notice = f'本场对话已达到工具调用预算上限，这次调用没有执行。请根据已经拿到的信息直接回复。'
            if pending_tool_calls:
                self._refuse_tool_calls(session,pending_tool_calls,'session_tool_budget_exhausted',notice)
        else:
            notice = f'本轮工具调用次数已到上限（{agent.max_toolcalls} 次），这次调用没有执行。请根据已经拿到的信息直接回复。'
            if pending_tool_calls:
                self._refuse_tool_calls(session,pending_tool_calls,'tool_budget_exhausted',notice)
            session.emit('SystemError',{'code':'tool_limit_reached','message':'已达到工具调用次数上限'})
        if session.turn_stats is not None:
            session.turn_stats['end_reason'] = reason

        budget_hit = session.budget.check_before_model(estimated_input_tokens=estimate_messages_tokens(session.message_list))
        if budget_hit:
            raise _BudgetExceeded(*budget_hit)

        final_rq = await self._chat(session,messages=session.message_list,with_tools=False,stream_key=session.next_stream_key())
        session.message_insert(final_rq,source=agent.agent_name)
        return final_rq.get('content') or ''


    # 上一轮如果断在「模型要了工具、结果还没写回」的位置（进程被杀、服务重启），
    # 历史末尾会挂着没有结果的调用，下一次请求会被模型接口拒掉。开新一轮之前先补齐
    def _close_dangling_toolcalls(self,session):
        answered = set()
        for message in reversed(session.message_list):
            if message.get('role') == 'tool':
                answered.add(message.get('tool_call_id'))
                continue
            if message.get('role') == 'assistant' and message.get('tool_calls'):
                dangling = [tc for tc in message['tool_calls'] if tc.get('id') not in answered]
                if dangling:
                    self._refuse_tool_calls(session,dangling,'tool_interrupted','这次调用没有执行：上一轮在执行前被中断了。')
            break


    # 一轮的 ReAct 主体：发首条消息，有工具调用就执行再问，直到模型不再要工具或到上限
    async def run_turn(self,session,message:str,source:str='user',images:list[str]|None=None)->str:
        agent = session.agent
        detail = {'input_message':message}
        if images:
            detail['input_images'] = images
        session.trace.trace_record(trace_type='input',source=source,loop_round=session.round,trace_detail=detail)

        # 上下文超阈值时先做一次无记忆依赖的摘要压缩，再发本轮请求
        await compact_session(session,hooks=self.hooks)

        agent_rq = await self._sent_message_api(session,stream_key=session.next_stream_key(),message_content=message,source=source,images=images)
        tool_round = 0

        while agent_rq.get('tool_calls'):
            # 会话级工具调用预算检查
            tool_budget_hit = session.budget.check_before_tool(len(agent_rq['tool_calls']))
            if tool_budget_hit:
                reason,msg = tool_budget_hit
                self._refuse_tool_calls(session,agent_rq['tool_calls'],'session_tool_budget_exhausted',msg)
                session.emit('SystemError',{'code':reason,'message':msg})
                if session.budget.check_before_model(estimated_input_tokens=estimate_messages_tokens(session.message_list)) is None:
                    return await self._force_final_reply(session,[],reason=reason)
                if session.turn_stats is not None:
                    session.turn_stats['end_reason'] = reason
                return ''
            # 模型还想要工具，但次数已经用完：强制收尾
            if tool_round >= agent.max_toolcalls:
                return await self._force_final_reply(session,agent_rq['tool_calls'])
            # 时间软上限：一轮拖太久，用户等不起。到点不再执行新的工具，让模型用已有信息收尾
            if session.turn_stats is not None and self._active_elapsed(session.turn_stats) > TURN_SOFT_SECONDS:
                return await self._force_final_reply(session,agent_rq['tool_calls'],reason=StopReason.TIME_LIMIT.value)

            tool_round += 1
            await self._tool_calls_api(session,agent_rq['tool_calls'])
            agent_rq = await self._sent_message_api(session,stream_key=session.next_stream_key(),budget_note=self._budget_note(session,tool_round))

        # 不调工具即本轮结束
        return agent_rq.get('content') or ''


    # 顶层入口：一条外部输入的完整一轮。钩子边界和错误边界都收在这里。
    # source 记谁把消息送进来的，与 trace 的 source 同一套词汇
    # images：这条消息附带的图片引用（web 层已存好文件），没有就是 None
    async def run_loop(self,session,message:str,source:str='user',images:list[str]|None=None)->str:
        if not message:
            return ''

        session.busy = True
        loop_round = session.round
        # 上一轮之后才到的迟到结果不带进新一轮：新一轮的消息里本来就附着页面现状
        session.late_client_results = []
        result = ''
        session.turn_stats = {'t0':perf_counter(),'first_token_ms':None,'first_content_ms':None,'model_calls':0,
                              'tool_calls':0,'tool_errors':0,'tools':[],'end_reason':StopReason.NORMAL.value,'user_wait_s':0.0}
        # 这一轮从哪个页面、什么设备、哪个前端版本发来的，以及引擎和提示词版本：排查和评估时对得上号
        # 读原始 records[0]，这样压缩合并摘要后 prompt_hash 不会跟着变
        base_messages = [r['message'] for r in session.records] if session.records else session.message_list
        prompt = next((m.get('content') or '' for m in base_messages if m.get('role') == 'system'),'')
        session.trace.trace_record(trace_type='turn_context',source='system',loop_round=loop_round,trace_detail={
            'client':session.turn_client or {},
            'engine_version':ENGINE_VERSION,
            'prompt_hash':hashlib.sha1(prompt.encode()).hexdigest()[:12],
            'model_name':session.agent.model_name,
        })
        # 断线重连的补发只覆盖当前这一轮
        session.channel.reset_replay()
        session.emit('LoopStart')
        if source == 'user':
            session.emit('UserInput',{'message':message})

        try:
            self._close_dangling_toolcalls(session)
            if self.hooks:
                await self.hooks.trigger(hook_point='before_loop',session=session,source=source,message=message)

            result = await self.run_turn(session,message=message,source=source,images=images)

        except _BudgetExceeded as ee:
            result = ''
            session.turn_stats['end_reason'] = ee.reason
            session.emit('SystemError',{'code':ee.reason,'message':ee.message})

        except asyncio.CancelledError:
            # 用户点了停止（POST /cancel）：这一轮到此为止。已经写进对话的照留，
            # 没写回结果的工具调用下一轮开头会被补上「被中断」的回执
            result = ''
            session.turn_stats['end_reason'] = StopReason.CANCELLED.value
            session.emit('SystemError',{'code':'cancelled','message':'已停止'})

        except LoopAPIError as ee:
            result = f'[系统错误] 模型调用失败，本轮未完成：{ee}'
            session.turn_stats['end_reason'] = StopReason.MODEL_ERROR.value
            session.emit('SystemError',{'code':'model_api_error','message':result})

        except Exception as ee:
            # 工具异常已被 match_tool 收口、模型接口异常已在上面处理，能走到这里的是引擎自己的故障（比如落盘失败）。
            # 同样不能炸穿：这场对话报错收场，进程里其他对话不受影响
            result = f'[系统错误] 引擎内部出错，本轮未完成：{type(ee).__name__}: {ee}'
            session.turn_stats['end_reason'] = StopReason.INTERNAL_ERROR.value
            logger.exception('loop_error session=%s',session.session_id)
            session.trace.trace_record(
                trace_type='loop_error',source='system',loop_round=loop_round,
                trace_detail={'error':f'{type(ee).__name__}: {ee}','traceback':traceback.format_exc()}
            )
            session.emit('SystemError',{'code':'internal_error','message':result})

        finally:
            stats = session.turn_stats
            session.turn_stats = None
            session.turn_client = None
            session.last_stop_reason = stats['end_reason']
            usage_snapshot = session.budget.snapshot()
            session.trace.trace_record(trace_type='turn_summary',source='system',loop_round=loop_round,trace_detail={
                'total_ms':round((perf_counter()-stats['t0'])*1000),
                'user_wait_ms':round(stats.get('user_wait_s',0.0)*1000),
                'first_token_ms':stats['first_token_ms'],
                'first_content_ms':stats['first_content_ms'],
                'model_calls':stats['model_calls'],
                'tool_calls':stats['tool_calls'],
                'tool_errors':stats['tool_errors'],
                'tools':stats['tools'],
                'end_reason':stats['end_reason'],
                'stop_reason':stats['end_reason'],
                'usage':usage_snapshot,
                'answer':(result or '')[:2000],
            })
            if self.hooks:
                await self.hooks.trigger(hook_point='after_loop',session=session)
            session.close_round()
            # 先放开再发 LoopEnd：显示端收到 LoopEnd 立刻发下一条消息时，不会撞上「还在跑」
            session.busy = False
            session.emit('LoopEnd',{'stop_reason':stats['end_reason'],'usage':usage_snapshot},loop_round=loop_round)

        return result
