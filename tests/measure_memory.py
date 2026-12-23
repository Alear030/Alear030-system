"""量服务进程的内存：空闲时、几场对话同时进行时、结束后。用来决定服务器买多大。

这不是自动测试（文件名不以 test_ 开头，pytest 不会收），它会真的调模型。用法：

    先在另一个终端起服务：  python main.py
    再跑：                  python tests/measure_memory.py --sessions 2

读数来自服务自己的 /api/health（进程常驻内存和启动以来的峰值），所以量的就是服务进程本身。
只用标准库。
"""
import argparse
import json
import threading
import time
import urllib.request


MESSAGES = [
    '你好，我是第 {n} 位测试的人。先查一下现在几点。',
    '离 2027-06-01 还有多少天？然后写一段 300 字左右的项目周报模板。',
    '把刚才那段模板压缩成 5 条要点。',
]


def get_json(url:str)->dict:
    with urllib.request.urlopen(url,timeout=30) as response:
        return json.load(response)

def post_json(url:str,body:dict)->dict:
    request = urllib.request.Request(url,data=json.dumps(body).encode('utf-8'),headers={'Content-Type':'application/json'},method='POST')
    with urllib.request.urlopen(request,timeout=30) as response:
        return json.load(response)


# 一场对话：接上事件流，逐条发消息，每条等到 LoopEnd 再发下一条
def talk(base:str,n:int,result:dict):
    session_id = post_json(f'{base}/api/sessions',{})['session_id']
    errors = 0
    with urllib.request.urlopen(f'{base}/api/sessions/{session_id}/events',timeout=300) as stream:
        pending = list(MESSAGES)
        for raw in stream:
            line = raw.decode('utf-8').rstrip('\n')
            if line == 'event: StreamReady' or line == 'event: LoopEnd':
                if not pending:
                    break
                post_json(f'{base}/api/sessions/{session_id}/messages',{'content':pending.pop(0).format(n=n)})
            elif line == 'event: SystemError':
                errors += 1
    result[n] = {'session_id':session_id,'system_errors':errors}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url',default='http://127.0.0.1:8030')
    parser.add_argument('--sessions',type=int,default=2)
    args = parser.parse_args()
    base = args.url.rstrip('/')

    before = get_json(f'{base}/api/health')
    print('开始前  ',json.dumps(before,ensure_ascii=False))

    # 对话进行的同时，每 0.2 秒读一次内存，记下最高值和同时在跑的对话数
    samples = []
    stop = threading.Event()
    def sample():
        while not stop.is_set():
            try:
                health = get_json(f'{base}/api/health')
                samples.append((health['memory'].get('rss_mb',0),health['sessions_busy']))
            except Exception:
                pass
            time.sleep(0.2)
    sampler = threading.Thread(target=sample,daemon=True)
    sampler.start()

    result = {}
    started = time.time()
    threads = [threading.Thread(target=talk,args=(base,n,result)) for n in range(1,args.sessions+1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.time()-started
    stop.set()
    sampler.join()

    after = get_json(f'{base}/api/health')
    print('结束后  ',json.dumps(after,ensure_ascii=False))
    print(f'{args.sessions} 场对话各 {len(MESSAGES)} 轮，用时 {elapsed:.1f} 秒，系统错误 {sum(r["system_errors"] for r in result.values())} 次')
    print(f'进行中采样 {len(samples)} 次：常驻内存最高 {max(s[0] for s in samples)} MB，同时在跑的对话最多 {max(s[1] for s in samples)} 场')
    print(f'常驻内存：开始前 {before["memory"].get("rss_mb")} MB → 结束后 {after["memory"].get("rss_mb")} MB；进程启动以来峰值 {after["memory"].get("peak_rss_mb")} MB')


if __name__ == '__main__':
    main()
