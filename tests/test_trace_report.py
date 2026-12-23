"""trace 汇总：按回归标记或题库把对话分成回归和真实，report_issue 分开列。"""
import json
import subprocess
import sys

from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent/'deploy'/'trace_report.py'


def _write(folder:Path,name:str,question:str,tag:str|None,issue:str|None):
    client = {'page':'/','where':'首页'}
    if tag:
        client['tag'] = tag
    rows = [
        {'time_stamp':'20261222_100000_000001','trace_type':'turn_context','source':'system','loop_round':1,'trace_detail':{'client':client}},
        {'time_stamp':'20261222_100000_000002','trace_type':'input','source':'user','loop_round':1,'trace_detail':{'input_message':question+'\n\n（网页附带：使用者此刻在首页）'}},
    ]
    if issue:
        rows.append({'time_stamp':'20261222_100001_000000','trace_type':'issue','source':'web','loop_round':1,'trace_detail':{'kind':'cannot_find','detail':issue}})
    rows.append({'time_stamp':'20261222_100002_000000','trace_type':'turn_summary','source':'system','loop_round':1,'trace_detail':{'total_ms':2000,'end_reason':'normal'}})
    (folder/f'{name}.jsonl').write_text('\n'.join(json.dumps(r,ensure_ascii=False) for r in rows),encoding='utf-8')


def _run(folder:Path,*extra)->str:
    out = folder/'report.md'
    subprocess.run([sys.executable,str(SCRIPT),str(folder),'-o',str(out),*extra],check=True,capture_output=True)
    return out.read_text(encoding='utf-8')


def test_split_by_tag_and_questions(tmp_path):
    traces = tmp_path/'t'
    traces.mkdir()
    _write(traces,'20261222_100000_a','带我去火星殖民系统的 PRD','regression','找不到火星')
    _write(traces,'20261222_100000_b','带我去火星殖民系统的 PRD','regression','找不到火星')
    _write(traces,'20261222_100000_c','老回归题','',None)
    _write(traces,'20261222_100000_d','分数如何计算？',None,'资料缺了评分口径')
    questions = tmp_path/'q.json'
    questions.write_text(json.dumps({'cases':[{'id':'old','q':'老回归题'}]},ensure_ascii=False),encoding='utf-8')

    text = _run(traces,'--questions',str(questions))
    assert '真实 1 场、回归 3 场' in text
    real = text.split('### 真实使用')[1].split('### 回归')[0]
    assert '资料缺了评分口径' in real and '火星' not in real
    assert 'cannot_find · 带我去火星殖民系统的 PRD ×2' in text.split('### 回归')[1]

    only_real = _run(traces,'--questions',str(questions),'--only','real')
    assert '真实 1 场、回归 0 场' in only_real
    assert '20261222_100000_a' not in only_real
