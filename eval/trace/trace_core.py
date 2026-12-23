import json
import threading

from datetime import datetime
from pathlib import Path


# 一场对话一个 Trace 实例、一个 jsonl 文件。
# Alear030 的 Trace 是类级单例（Trace._current + 类方法 trace_record），整个进程只有一份；
# 这里每场对话各持有自己的，写的时候不可能写进别人的文件
#
# 记录类型：
#   session_start / session_restore   对话建立 / 从盘上读回
#   input             送进模型的一条输入（source 标明谁送的：user、system 等）
#   assistant_output  一次模型调用的完整产出：思考、正文、工具调用、token 用量、耗时
#   tool_call         一次工具调用：参数原文、状态、错误、结果、耗时
#   model_error       一次模型调用失败
#   loop_error        引擎自身的故障（带调用栈）
#   trace_end         对话从内存放掉时记一条，带上写文件失败的记录
class Trace:

    def __init__(self,trace_id:str,trace_dir:Path):
        self.trace_id = trace_id
        trace_dir.mkdir(parents=True,exist_ok=True)
        self.trace_file_path = trace_dir/f'{trace_id}.jsonl'
        self.trace_file_path.touch(exist_ok=True)
        # 同步工具在线程里跑，将来若有工具自己记 trace，就会和事件循环同时写
        self.trace_file_lock = threading.Lock()
        self.trace_error_list = []


    def trace_record(self,trace_type:str,loop_round:int|str='',stream_key:str='',source:str='',trace_detail:dict|None=None):
        trace_line = {
            # 精度到微秒：工具执行常在 1 秒内，秒级时间戳相减直接归零
            'time_stamp':datetime.now().strftime('%Y%m%d_%H%M%S_%f'),
            'trace_type':trace_type,
            'source':source,
            'loop_round':loop_round,
            'stream_key':stream_key,
            'trace_detail':trace_detail if isinstance(trace_detail,dict) else {'detail':str(trace_detail)} if trace_detail is not None else {},
        }
        self._trace_file_write(trace_line)


    # trace 自己不能成为崩溃点：序列化失败就只留骨架，写文件失败就记在内存里
    def _trace_file_write(self,trace_line:dict):
        try:
            trace_text = json.dumps(trace_line,ensure_ascii=False,default=str)
        except Exception as ee:
            fallback = {key:trace_line.get(key) for key in ('time_stamp','trace_type','source','loop_round','stream_key')}
            fallback['trace_detail'] = {'trace_error':f'{type(ee).__name__} : {ee}'}
            trace_text = json.dumps(fallback,ensure_ascii=False,default=str)

        with self.trace_file_lock:
            try:
                with open(self.trace_file_path,'a',encoding='utf-8') as trace_file:
                    trace_file.write(trace_text+'\n')
            except Exception as ee:
                self.trace_error_list.append({'trace_file_write_error':f'{type(ee).__name__} : {ee}','trace_line':trace_text})


    def trace_end(self):
        self.trace_record(trace_type='trace_end',source='system',trace_detail={'trace_error_list':list(self.trace_error_list)})
