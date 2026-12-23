import asyncio

from collections import deque
from datetime import datetime

from config import EVENT_REPLAY_SIZE,EVENT_BACKLOG_LIMIT


# 一个接收端（比如一条浏览器的事件流连接）
class Subscription:

    def __init__(self):
        self.queue:asyncio.Queue = asyncio.Queue()
        # 积压太多被通道断开时置 True，接收端看到后结束这条连接，由浏览器带着上次的序号重连
        self.overflow:bool = False


# 一场对话的事件通道：循环往里发，零个或多个接收端从里面收。
# 对应 Alear030 的 loop.emit → TUI，那边是一个进程只有一个 TUI 挂着；这里每场对话各一条通道
#
# 事件形状（publish 时补上 seq 和 time）：
#   {seq, time, event, session_id, agent_name, round, stream_id, content}
# seq 在一场对话内单调递增，接收端断线后用它告诉通道「我收到哪了」
class EventChannel:

    def __init__(self):
        self.seq:int = 0
        # 只为断线重连留一段最近的事件，新一轮开始时清掉：更早的内容显示端从对话记录里取
        self.replay:deque = deque(maxlen=EVENT_REPLAY_SIZE)
        self.subscribers:set[Subscription] = set()

    def publish(self,event:dict)->dict:
        self.seq += 1
        event['seq'] = self.seq
        event['time'] = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.replay.append(event)

        for sub in list(self.subscribers):
            if sub.queue.qsize() >= EVENT_BACKLOG_LIMIT:
                sub.overflow = True
                self.subscribers.discard(sub)
                continue
            sub.queue.put_nowait(event)
        return event

    # after_seq 为 None：只收之后的新事件；给了数字：先补发缓冲里序号比它大的，再接着收新的
    def subscribe(self,after_seq:int|None=None)->Subscription:
        sub = Subscription()
        if after_seq is not None:
            for event in self.replay:
                if event['seq'] > after_seq:
                    sub.queue.put_nowait(event)
        self.subscribers.add(sub)
        return sub

    def unsubscribe(self,sub:Subscription):
        self.subscribers.discard(sub)

    def reset_replay(self):
        self.replay.clear()
