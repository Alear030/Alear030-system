import asyncio
import json
import logging
import re
import time
import uuid

from datetime import datetime
from pathlib import Path

from config import SESSION_IDLE_SECONDS
from eval import Trace

from .budget import BudgetScope,SessionBudget,StopReason
from .channel_core import EventChannel
from .client_tools import ClientTools

logger = logging.getLogger('alear030_system.session')

# 对话编号的形状。外面传进来的编号先过这个再去碰文件系统，挡住拿编号拼路径的把戏
SESSION_ID_PATTERN = re.compile(r'^\d{8}_\d{6}_[0-9a-f]{12}$')


def _now()->str:
    return datetime.now().strftime('%Y%m%d_%H%M%S_%f')


# 一场对话的全部运行状态都在这一个对象上：消息列表、轮次、流计数、落盘文件、trace、事件通道。
# Alear030 里这些散在进程级单例上（agent.message_list、Loop.stream_id、Trace._current），
# 一个进程只能有一场对话；这里收拢到 Session，一个进程里可以有很多个互不相干的 Session
#
# 对话文件是 jsonl，只追加不改写：
#   第一行  {"record":"session","session_id","agent_name","created_at"[,"scope"]}
#   之后    {"record":"message","round","source","time","message":{...}}
# message 就是模型看到的那条消息原样，所以把文件从头读一遍就能还原出 message_list
class Session:

    def __init__(self,session_id:str,agent,session_path:Path,trace:Trace,scope:str|None=None):
        self.session_id = session_id
        self.agent = agent
        # 访问范围：前面的代理替受限访客（如分享链接）开对话时带来的一个不透明的字符串，引擎不解读。
        # 开对话时定下、落进对话文件第一行，之后不变；这场对话的每个请求都要带同一个范围（web 层核对），
        # 调外部服务时原样转给声明了 scope_aware 的服务，没声明的服务和引擎自己没声明 scope_ok 的工具对它不可见
        self.scope = scope
        self.session_path = session_path
        # 用户消息附带的图片存在这里（见 session_image.py），和对话文件、trace 同一个数据目录下
        self.image_dir = session_path.parent.with_name('session_image')/session_id
        self.trace = trace
        self.channel = EventChannel()
        # 浏览器声明的、交给它执行的工具（见 client_tools.py）
        self.client_tools = ClientTools(self)

        # 模型看到的消息列表；records 是同一批消息带上轮次和来源，给显示端看历史用
        self.message_list:list[dict] = []
        self.records:list[dict] = []

        self.round:int = 1
        # 本轮第几条流：一次模型调用分配一个，和 round 一起组成 stream_key
        self.stream_id:int = 0
        # 这场对话是否正有一轮在跑。一场对话同一时刻只跑一轮
        self.busy:bool = False
        self.turn_task = None
        # 本轮的统计（耗时、调用次数、结束原因）和浏览器报来的上下文（页面、设备、前端版本），只在一轮里有效
        self.turn_stats:dict|None = None
        self.turn_client:dict|None = None
        # 浏览器在超时之后才送到的结果：模型当时收到的是超时回执，下一次请求时补告诉它，
        # 免得它以为没执行、又做一遍（见 loop._budget_note）
        self.late_client_results:list[str] = []
        # 会话级 token / 调用预算和最近一次停止原因
        self.budget = SessionBudget(getattr(agent,'budget_config',None))
        self.last_stop_reason:str = StopReason.NORMAL.value
        # 上下文压缩状态：records 里永远留全量历史，message_list 只放合并摘要后的系统提示和近期原文
        self.compaction_summary:str = ''
        self.compacted_before:int = 1
        self.last_active:float = time.monotonic()


    # 追加一条消息：进消息列表，同时落盘。source 记这条消息是谁产生的（system / user / 身份名 / tool）
    def message_insert(self,message:dict,source:str):
        record = {'record':'message','round':self.round,'source':source,'time':_now(),'message':message}
        self.message_list.append(message)
        self.records.append(record)
        with open(self.session_path,'a',encoding='utf-8') as session_file:
            session_file.write(json.dumps(record,ensure_ascii=False)+'\n')
        self.last_active = time.monotonic()


    # 记下浏览器声明的客户端工具：进内存，也落一行盘，对话读回时还是这套工具
    def declare_client_tools(self,specs:dict):
        self.client_tools.declare(specs)
        record = {'record':'client_tools','time':_now(),'tools':list(specs.values())}
        with open(self.session_path,'a',encoding='utf-8') as session_file:
            session_file.write(json.dumps(record,ensure_ascii=False)+'\n')


    # 往这场对话的事件通道发一条事件。循环只管发，有没有人在收、几个人在收它不关心
    def emit(self,event:str,content:dict|None=None,stream_id:str='',loop_round:int|None=None):
        self.channel.publish({
            'event':event,
            'session_id':self.session_id,
            'agent_name':self.agent.agent_name,
            'round':self.round if loop_round is None else loop_round,
            'stream_id':stream_id,
            'content':content or {},
        })


    # 分配一条流的标识：{身份}_{轮次}_{本轮第几条流}，显示端拿它归拢增量，trace 拿它锚定 assistant_output
    def next_stream_key(self)->str:
        self.stream_id += 1
        return f'{self.agent.agent_name}_{self.round}_{self.stream_id}'


    def _rebuild_message_list(self):
        if not self.records:
            self.message_list = []
            return
        if self.compaction_summary and self.compacted_before > 1:
            base_system = (self.records[0]['message'].get('content') or '')
            merged = {'role':'system','content':f'{base_system}\n\n# 较早对话摘要\n\n{self.compaction_summary}'}
            self.message_list = [merged,*[r['message'] for r in self.records[self.compacted_before:]]]
        else:
            self.message_list = [r['message'] for r in self.records]


    # 应用一次上下文压缩：追加一条 compaction 记录，不改写之前的历史；重拼 message_list
    def apply_compaction(self,summary:str,kept_from_record:int):
        self.compaction_summary = summary
        self.compacted_before = max(1,min(kept_from_record,len(self.records)))
        self._rebuild_message_list()
        record = {'record':'compaction','time':_now(),'kept_from_record':self.compacted_before,'summary':summary}
        with open(self.session_path,'a',encoding='utf-8') as session_file:
            session_file.write(json.dumps(record,ensure_ascii=False)+'\n')
        self.last_active = time.monotonic()


    # 结束一轮：轮次递增和流计数归零必须同进同出，stream_key 的唯一性靠的是中段变了
    def close_round(self):
        if self.budget.totals['model_calls'] > 0 or self.budget.totals['tool_calls'] > 0:
            record = {'record':'budget','round':self.round,'time':_now(),'totals':self.budget.snapshot()}
            with open(self.session_path,'a',encoding='utf-8') as session_file:
                session_file.write(json.dumps(record,ensure_ascii=False)+'\n')
        self.round += 1
        self.stream_id = 0
        self.last_active = time.monotonic()


# 进程里所有对话的容器：新建、按编号取（内存里没有就从盘上读回）、放掉闲置的
class Sessions:

    def __init__(self,agents,session_dir:Path,trace_dir:Path,hooks=None):
        self.agents = agents
        self.session_dir = Path(session_dir)
        self.trace_dir = Path(trace_dir)
        self.hooks = hooks
        self.sessions:dict[str,Session] = {}
        self.session_dir.mkdir(parents=True,exist_ok=True)


    # 时间在前方便按文件名排序；后面接随机串——同一秒可以开很多场对话，
    # 而且浏览器只凭编号认对话，编号不能被猜到
    def _generate_session_id(self)->str:
        return f'{datetime.now().strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:12]}'


    # scope：受限对话的访问范围（见 Session.scope）；system_prompt：这场对话自己的系统提示（受限对话用），不给就用身份的
    async def create(self,agent_name:str,scope:str|None=None,system_prompt:str|None=None)->Session:
        agent = self.agents[agent_name]
        session_id = self._generate_session_id()
        session_path = self.session_dir/f'{session_id}.jsonl'

        header = {'record':'session','session_id':session_id,'agent_name':agent.agent_name,'created_at':_now()}
        if scope is not None:
            header['scope'] = scope
        session_path.write_text(json.dumps(header,ensure_ascii=False)+'\n',encoding='utf-8')

        session = Session(session_id=session_id,agent=agent,session_path=session_path,trace=Trace(trace_id=session_id,trace_dir=self.trace_dir),scope=scope)
        start = {'agent_name':agent.agent_name,'model_name':agent.model_name}
        if scope is not None:
            start['scope'] = scope
        session.trace.trace_record(trace_type='session_start',source='system',trace_detail=start)
        # 系统提示是这场对话的第一条消息，round 记 0；之后它就是对话事实的一部分，身份的提示词改了也不回头改它
        session.round = 0
        session.message_insert({'role':'system','content':agent.system_prompt if system_prompt is None else system_prompt},source='system')
        session.round = 1

        self.sessions[session_id] = session
        if self.hooks:
            await self.hooks.trigger(hook_point='before_session',session=session)
        await self.sweep()
        return session


    # 按编号取对话。内存里没有就试着从盘上读回：服务重启、或对话闲置被放掉之后，浏览器手里的编号仍然有效
    def get(self,session_id:str)->Session|None:
        if not isinstance(session_id,str) or not SESSION_ID_PATTERN.match(session_id):
            return None
        session = self.sessions.get(session_id)
        if session:
            return session
        session = self._restore(session_id)
        if session:
            self.sessions[session_id] = session
        return session


    def _restore(self,session_id:str)->Session|None:
        session_path = self.session_dir/f'{session_id}.jsonl'
        if not session_path.exists():
            return None

        header = None
        records = []
        client_tools = None
        budget_totals = None
        compaction_record = None
        for line in session_path.read_text(encoding='utf-8').splitlines():
            # 进程被杀时最后一行可能只写了一半，读不出来的行跳过
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get('record') == 'session':
                header = record
            elif record.get('record') == 'message':
                records.append(record)
            elif record.get('record') == 'client_tools':
                client_tools = {t['name']:t for t in record.get('tools') or []}
            elif record.get('record') == 'budget':
                budget_totals = record.get('totals')
            elif record.get('record') == 'compaction':
                compaction_record = record

        if not header or not records:
            return None
        agent = self.agents.get(header.get('agent_name'))
        if not agent:
            logger.error('session_restore_skip %s: 身份 %s 已不在配置里',session_id,header.get('agent_name'))
            return None

        session = Session(session_id=session_id,agent=agent,session_path=session_path,trace=Trace(trace_id=session_id,trace_dir=self.trace_dir),
                          scope=header.get('scope'))
        session.records = records
        if client_tools:
            session.client_tools.declare(client_tools)
        if budget_totals:
            session.budget.load_totals(budget_totals)
            if session.budget.config and session.budget.config.scope == BudgetScope.FORWARD_LOOKING.value:
                session.budget.mark_forward_baseline()
        if compaction_record and compaction_record.get('summary'):
            session.compaction_summary = compaction_record['summary']
            session.compacted_before = max(1,min(int(compaction_record.get('kept_from_record') or 1),len(records)))
        session._rebuild_message_list()
        session.round = max(record.get('round',0) for record in records)+1
        session.trace.trace_record(trace_type='session_restore',source='system',loop_round=session.round,trace_detail={'message_count':len(records)})
        return session


    # 放掉闲置的对话：没在跑、没人在收事件、超过闲置时限。只是从内存里拿掉，盘上的文件不动
    async def sweep(self,idle_seconds:float=SESSION_IDLE_SECONDS)->int:
        now = time.monotonic()
        idle_ids = [
            session_id for session_id,session in self.sessions.items()
            if not session.busy and not session.channel.subscribers and now-session.last_active >= idle_seconds
        ]
        for session_id in idle_ids:
            await self._release(self.sessions.pop(session_id))
        return len(idle_ids)


    async def _release(self,session:Session):
        if self.hooks:
            await self.hooks.trigger(hook_point='after_session',session=session)
        session.trace.trace_end()


    # 服务退出时：停掉还在跑的轮次，逐个收尾
    async def shutdown(self):
        running = [session.turn_task for session in self.sessions.values() if session.turn_task and not session.turn_task.done()]
        for task in running:
            task.cancel()
        # 等它们真的停下来（各自的 finally 要跑完）再记 trace_end
        if running:
            await asyncio.gather(*running,return_exceptions=True)
        for session in list(self.sessions.values()):
            await self._release(session)
        self.sessions.clear()
