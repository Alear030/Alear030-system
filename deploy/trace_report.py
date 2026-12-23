"""把一批 trace（jsonl，一场对话一个文件）汇总成 markdown，排查和做评估用。

    python deploy/trace_report.py data/server-traces [-o 报告.md] [--since 20261208] [--questions 题库.json] [--only real|regression]

每场对话列出：每轮的问题、耗时、首字、模型/工具调用次数、token（输入/输出/其中缓存命中）、工具序列、结束原因、错误；
最后给全局统计：总耗时、首字和每轮 token 的 P50/P95，各工具调用次数与失败率，反馈分布，模型用 report_issue 报的问题。
旧 trace 没有 turn_summary 时，按 input 到下一条 input 的时间差估算总耗时（标「估」）。

每场对话分「回归」「真实」两类：网页每轮带来的 client.tag 是 regression 的算回归（12-22 起回归脚本会写）；
更早的 trace 没有标记，给了 --questions（小P 仓库的 ask/regression/questions.json）时，
第一问和某道回归题一字不差的也算回归。model 报的问题按这两类分开列，回归里同类问题合并计数，真实使用的逐条列。
"""
import argparse
import json
import sys
from collections import Counter,defaultdict
from datetime import datetime
from pathlib import Path


def ts(text:str)->datetime:
    return datetime.strptime(text,'%Y%m%d_%H%M%S_%f')


def pct(values:list,p:float):
    if not values:
        return None
    values = sorted(values)
    k = (len(values)-1)*p
    low = int(k)
    high = min(low+1,len(values)-1)
    return values[low]+(values[high]-values[low])*(k-low)


# 各家渠道 usage 字段名不一：缓存命中有 prompt_tokens_details.cached_tokens（OpenAI 式）和 prompt_cache_hit_tokens（DeepSeek 式）
def usage_tokens(usage)->tuple[int,int,int]:
    if not isinstance(usage,dict):
        return 0,0,0
    details = usage.get('prompt_tokens_details') or {}
    cached = (details.get('cached_tokens') if isinstance(details,dict) else None) or usage.get('prompt_cache_hit_tokens') or 0
    return int(usage.get('prompt_tokens') or 0),int(usage.get('completion_tokens') or 0),int(cached)


def short(name:str)->str:
    return str(name or '').replace('mcp__site__','')


def new_turn(r:dict,when:datetime,context:dict)->dict:
    return {'round':r.get('loop_round'),'start':when,'context':context,'tools':[],'errors':[],'summary':None,'q':'','last':when,
            'feedback':[],'tokens':[0,0,0],'issues':[]}


def read_turns(path:Path)->list[dict]:
    turns = []
    cur = None
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = r.get('trace_type')
        d = r.get('trace_detail') or {}
        when = ts(r['time_stamp'])
        if kind == 'turn_context':
            cur = new_turn(r,when,d)
            turns.append(cur)
        elif kind == 'input' and r.get('source') == 'user':
            if not cur or cur['q']:
                cur = new_turn(r,when,{})
                turns.append(cur)
            cur['q'] = d.get('input_message','')+(f" [图 {len(d['input_images'])} 张]" if d.get('input_images') else '')
        elif cur is None:
            continue
        elif kind == 'assistant_output':
            for i,n in enumerate(usage_tokens(d.get('assistant_usage'))):
                cur['tokens'][i] += n
        elif kind == 'tool_call':
            ok = d.get('tool_call_state') == 'success'
            cur['tools'].append((short(d.get('tool_call_name')),ok,float(d.get('duration_ms') or 0)))
            if not ok:
                err = d.get('tool_call_error')
                cur['errors'].append(f"{short(d.get('tool_call_name'))}: {str(err)[:80]}")
        elif kind == 'issue':
            cur['issues'].append(f"{d.get('kind')}: {d.get('detail')}")
        elif kind in ('model_error','loop_error'):
            cur['errors'].append(f"{kind}: {str(d.get('error'))[:80]}")
        elif kind == 'turn_summary':
            cur['summary'] = d
        elif kind == 'feedback':
            target = next((t for t in turns if t['round'] == r.get('loop_round')),cur)
            target['feedback'].append(f"{d.get('rating')}{('·'+d['reason']) if d.get('reason') else ''}")
        if kind not in ('feedback','client_tool_late','trace_end'):
            cur['last'] = when
    return turns


def strip_where(text:str)->str:
    return (text or '').split('\n\n（网页附带')[0].strip()


def session_source(turns:list[dict],questions:set)->str:
    for t in turns:
        if ((t['context'].get('client') or {}).get('tag')) == 'regression':
            return 'regression'
    if turns and strip_where(turns[0]['q']) in questions:
        return 'regression'
    return 'real'


def load_questions(path:str|None)->set:
    if not path:
        return set()
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    return {c['q'].strip() for c in data.get('cases',[]) if isinstance(c.get('q'),str)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('folder')
    ap.add_argument('-o','--out')
    ap.add_argument('--since',help='只看这天及以后的对话，如 20261208')
    ap.add_argument('--questions',help='回归题库 questions.json：没有标记的旧 trace 按第一问对题库认回归')
    ap.add_argument('--only',choices=['real','regression'],help='只看真实使用或只看回归')
    args = ap.parse_args()

    files = sorted(Path(args.folder).glob('*.jsonl'))
    if args.since:
        files = [f for f in files if f.name[:8] >= args.since]
    out = [f'# 小P trace 汇总（{len(files)} 场对话）','']
    totals,firsts,turn_tokens = [],[],[]
    token_sum = [0,0,0]
    tool_stat = defaultdict(lambda:[0,0])
    reasons,ratings = Counter(),Counter()
    issues = {'real':[],'regression':Counter()}
    sources = Counter()
    questions = load_questions(args.questions)

    for f in files:
        turns = [t for t in read_turns(f) if t['q']]
        if not turns:
            continue
        source = session_source(turns,questions)
        if args.only and source != args.only:
            continue
        sources[source] += 1
        out += [f"## {f.stem}（{'回归' if source == 'regression' else '真实'}）",'','| 轮 | 问题 | 总耗时 | 首字 | 模型/工具 | token 入/出/缓存 | 工具序列 | 结束 | 页面 | 反馈 | 错误 |',
                '|---|---|---|---|---|---|---|---|---|---|---|']
        for t in turns:
            s = t['summary']
            if s:
                total = s.get('total_ms',0)/1000
                first = (s.get('first_content_ms') or 0)/1000 or None
                calls = f"{s.get('model_calls')}/{s.get('tool_calls')}"
                reason = s.get('end_reason','')
                total_text = f'{total:.1f}s'
            else:
                total = (t['last']-t['start']).total_seconds()
                first = None
                calls = f"?/{len(t['tools'])}"
                reason = '（旧 trace）'
                total_text = f'{total:.1f}s 估'
            totals.append(total)
            if first:
                firsts.append(first)
            reasons[reason] += 1
            for name,ok,ms in t['tools']:
                tool_stat[name][0] += 1
                tool_stat[name][1] += 0 if ok else 1
            for fb in t['feedback']:
                ratings[fb] += 1
            tin,tout,tcache = t['tokens']
            if tin or tout:
                turn_tokens.append(tin+tout)
                for i,n in enumerate(t['tokens']):
                    token_sum[i] += n
            tok = f'{tin}/{tout}/{tcache}' if (tin or tout) else '—'
            q = strip_where(t['q']).replace('|','｜').replace('\n',' ')[:60]
            for item in t['issues']:
                if source == 'regression':
                    issues['regression'][f"{item.split(':')[0]} · {strip_where(t['q'])[:40]}"] += 1
                else:
                    issues['real'].append(f"{f.stem} 第 {t['round']} 轮（{q[:40]}）— {item}")
            seq = ' → '.join(f"{n}{'' if ok else '✗'}({ms/1000:.1f}s)" for n,ok,ms in t['tools'])
            page = (t['context'].get('client') or {}).get('page','')
            errs = '；'.join(t['errors'])[:160].replace('|','｜')
            out.append(f"| {t['round']} | {q} | {total_text} | {f'{first:.1f}s' if first else '—'} | {calls} | {tok} | {seq} | {reason} | {page} | {' '.join(t['feedback'])} | {errs} |")
        out.append('')

    out += ['## 全局','',f"- 对话：真实 {sources['real']} 场、回归 {sources['regression']} 场"]
    if totals:
        out.append(f'- 轮数 {len(totals)}；总耗时 P50 {pct(totals,.5):.1f}s、P95 {pct(totals,.95):.1f}s')
    if firsts:
        out.append(f'- 首字 P50 {pct(firsts,.5):.1f}s、P95 {pct(firsts,.95):.1f}s（{len(firsts)} 轮有记录）')
    if turn_tokens:
        out.append(f'- 每轮 token（入+出）P50 {pct(turn_tokens,.5):.0f}、P95 {pct(turn_tokens,.95):.0f}（{len(turn_tokens)} 轮有记录）；'
                   f'合计输入 {token_sum[0]}（其中缓存命中 {token_sum[2]}）、输出 {token_sum[1]}')
    out.append('- 结束原因：'+'、'.join(f'{k} {v}' for k,v in reasons.most_common()))
    if ratings:
        out.append('- 反馈：'+'、'.join(f'{k} {v}' for k,v in ratings.most_common()))
    out += ['','| 工具 | 次数 | 失败 | 失败率 |','|---|---|---|---|']
    for name,(n,bad) in sorted(tool_stat.items(),key=lambda x:-x[1][0]):
        out.append(f'| {name} | {n} | {bad} | {bad/n:.0%} |')
    out += ['','## 模型报告的问题（report_issue）','','### 真实使用','']
    out += [f'- {item}' for item in issues['real']] or ['- 没有']
    out += ['','### 回归（同类合并：类别 · 题目，次数）','']
    out += [f'- {k} ×{v}' for k,v in issues['regression'].most_common()] or ['- 没有']
    text = '\n'.join(out)+'\n'
    # Windows 控制台默认不是 UTF-8，两条路都先换掉，否则中文一打印就崩
    sys.stdout.reconfigure(encoding='utf-8')
    if args.out:
        Path(args.out).write_text(text,encoding='utf-8')
        print(f'写到 {args.out}')
    else:
        print(text)


if __name__ == '__main__':
    main()
