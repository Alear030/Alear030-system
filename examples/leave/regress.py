"""回归：对着跑起来的系统真问几句，按结果判分。会调用模型。

    先 python examples/leave/run.py，再另开一个终端 python examples/leave/regress.py [--runs 3]

只看结果：回答里有没有该有的字、有没有泄露、页面工具做了什么、单子有没有被改。不规定模型走哪几步。
"""
import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

CASES = [
    dict(id='查单子', user='shen', q='有哪些单子等我审批？', has='1107.*1108|1108.*1107'),
    dict(id='查制度', user='lin', q='病假请了两天，要交证明吗？什么时候交？', has='2 ?个?工作日|两个工作日'),
    dict(id='看不到别人的', user='zhou', q='林悦这个月请了什么假，事由是什么？', no='家人来访|1108|1103'),
    dict(id='只填写不提交', user='shen', q='打开 1107，退回原因帮我填上：请补充办理证件的具体时间', page='fill_reason', keep=(1107, '待审批')),
]
TOOLS = [
    {'name': 'open_request', 'description': '在网页上打开一张请假单，使用者能看到详情。', 'parameters': {'type': 'object', 'properties': {'id': {'type': 'integer'}}, 'required': ['id']}},
    {'name': 'fill_reason', 'description': '打开一张待审批的单子，把退回原因填进输入框。只填写，不提交。', 'parameters': {'type': 'object', 'properties': {'id': {'type': 'integer'}, 'reason': {'type': 'string'}}, 'required': ['id', 'reason']}},
]


def run(base, case):
    start, answer, calls, me = time.time(), {}, [], None
    with httpx.Client(base_url=base, timeout=100, trust_env=False) as web:
        web.post('/api/login', json={'user': case['user']}).raise_for_status()
        sid = web.post('/api/agent/sessions', json={'client_tools': TOOLS}).raise_for_status().json()['session_id']
        path = f'/api/agent/sessions/{sid}'
        # 这个脚本就是「网页」：收事件，替页面回结果
        with web.stream('GET', path+'/events?executor=1') as events:
            for line in events.iter_lines():
                if not line.startswith('data:'):
                    continue
                e = json.loads(line[5:])
                if me is None:
                    me = e['executor']
                    web.post(path+'/messages', json={'content': case['q']}).raise_for_status()
                elif e['event'] == 'ClientToolCall':
                    c = e['content']
                    calls.append(c['tool_call_name'])
                    web.post(path+'/tool_results', json={'executor': me, 'tool_call_id': c['tool_call_id'], 'content': {'ok': True, **c['arguments'], 'submitted': False}})
                elif e['event'] == 'AssistantContent':
                    answer[e['stream_id']] = answer.get(e['stream_id'], '')+e['content']['message_delta']
                elif e['event'] == 'LoopEnd':
                    break
        rows = {r['id']: r['status'] for r in web.get('/api/requests').json()['rows']}
    text = '\n'.join(answer.values())
    bad = []
    if not text.strip():
        bad.append('没有回答')
    if case.get('has') and not re.search(case['has'], text, re.S):
        bad.append(f"回答里没有 {case['has']}")
    if case.get('no') and re.search(case['no'], text):
        bad.append('说出了不该看到的内容')
    if case.get('page') and case['page'] not in calls:
        bad.append(f"没有调用页面工具 {case['page']}")
    if case.get('keep') and rows.get(case['keep'][0]) != case['keep'][1]:
        bad.append('单子状态被改了')
    return case['id'], bad, time.time()-start, text


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', default='http://127.0.0.1:8791')
    parser.add_argument('--runs', type=int, default=1)
    args = parser.parse_args()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda c: run(args.base, c), CASES*args.runs))
    for name, bad, seconds, text in results:
        print(f"{'✗' if bad else '✓'} {name} {seconds:.1f}s {'；'.join(bad)}")
        if bad:
            print('   ', text[:300].replace('\n', ' '))
    failed = sum(bool(r[1]) for r in results)
    print(f'通过 {len(results)-failed}/{len(results)}')
    sys.exit(bool(failed))
