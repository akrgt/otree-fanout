"""Test bots for otree-fanout: enter at the front desk (/join) and play example_project to the end.

  python bots.py --desk http://127.0.0.1:8100 --n 16 --out <output folder> [--rate 4] [--idle 1] [--procs 2]

- No browser (httpx + websockets). On wait pages the bot opens the page's websocket like the real page
  does, and reloads on a message or after 20 seconds.
- --idle k: the first k bots leave on the contribution page of round 2 without answering (dropouts),
  to see whether the other three can still finish.
- --procs p: split the bots over p processes (so that the bots themselves are not limited to one core)
- Output: requests.csv (response time of every request), bots.csv (how each bot ended), summary.json
"""
import argparse
import asyncio
import csv
import html
import json
import multiprocessing
import random
import re
import statistics
import time
from pathlib import Path

import httpx
import websockets

SOCKET_RE = re.compile(r'((?:/group_by_arrival_time|/wait_page)\?[^"\'<>\s]+)')
WAIT_PAGES = ('GroupWait', 'ResultsWait')
WS_WAIT = 20


def page_name(url):
    m = re.search(r'/p/[^/]+/[^/]+/([^/]+)/\d+', str(url))
    return m.group(1) if m else None


class Bot:
    def __init__(self, label, idle, reqlog, t0, think):
        self.label, self.idle, self.reqlog, self.t0, self.think = label, idle, reqlog, t0, think
        self.rec = dict(label=label, idle=idle, end=None, errors=0, requests=0, host='', code='', wait_group_s='')

    async def req(self, c, method, url, page, **kw):
        t = time.perf_counter()
        r, status, err = None, None, ''
        try:
            r = await c.request(method, url, **kw)
            status = r.status_code
        except Exception as e:
            err = type(e).__name__
        self.rec['requests'] += 1
        if err or status >= 400:
            self.rec['errors'] += 1
        self.reqlog.append(dict(t=round(time.time() - self.t0, 3), label=self.label, page=page, method=method,
                                status=status, ms=round((time.perf_counter() - t) * 1000, 1), error=err))
        return r

    async def wait_on(self, c, r):
        here, t = page_name(r.url), time.time()
        url = str(r.url).split('?')[0]
        m = SOCKET_RE.search(r.text)
        if not m:
            self.rec['errors'] += 1
            return None
        # Same host as the page (wss under https), with the cookies a browser would send: behind the public
        # entrance the proxy picks the oTree server from the cookie fanout_inst.
        scheme = 'wss' if r.url.scheme == 'https' else 'ws'
        cookie = '; '.join(f'{k}={v}' for k, v in c.cookies.items())
        key = 'extra_headers' if int(websockets.__version__.split('.')[0]) < 14 else 'additional_headers'
        ws_url = f'{scheme}://{r.url.netloc.decode()}' + html.unescape(m.group(1))
        try:
            async with websockets.connect(ws_url, open_timeout=30, **({key: {'Cookie': cookie}} if cookie else {})) as ws:
                while True:
                    if time.time() > self.deadline:
                        self.rec['end'] = f'deadline@{here}'
                        return None
                    try:
                        await asyncio.wait_for(ws.recv(), timeout=WS_WAIT)
                    except asyncio.TimeoutError:
                        pass
                    r2 = await self.req(c, 'GET', url, here + '(reload)')
                    if r2 is None:
                        return None
                    if page_name(r2.url) != here:
                        if here == 'GroupWait':
                            self.rec['wait_group_s'] = round(time.time() - t, 1)
                        return r2
        except (OSError, websockets.exceptions.WebSocketException, asyncio.TimeoutError) as e:
            self.rec['errors'] += 1
            self.rec['end'] = f'ws_{type(e).__name__}@{here}'
            return None

    async def run(self, desk, delay, deadline):
        await asyncio.sleep(delay)
        self.deadline = deadline
        lo, hi = self.think
        async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
            r = await self.req(c, 'GET', f'{desk}/join', 'join', params={'participant_label': self.label})
            rounds_seen = 0
            while r is not None and time.time() < deadline:
                p, url = page_name(r.url), str(r.url).split('?')[0]
                self.rec['host'] = (c.cookies.get('fanout_inst') and f"inst{c.cookies.get('fanout_inst')}"
                                    or r.url.netloc.decode())
                if r.status_code >= 400 or p is None:
                    self.rec['end'] = f'HTTP{r.status_code}@{p}'
                    break
                if p in WAIT_PAGES:
                    r = await self.wait_on(c, r)
                    continue
                if p == 'Finish':
                    m = re.search(r'id="completion_code">\s*(\w+)\s*<', r.text)
                    self.rec['end'], self.rec['code'] = 'Finish', m.group(1) if m else ''
                    break
                await asyncio.sleep(random.uniform(lo, hi))
                if p == 'Intro':
                    data = {'consent': 'True'}
                elif p == 'Contribute':
                    rounds_seen += 1
                    if self.idle and rounds_seen == 2:
                        self.rec['end'] = 'left@Contribute2'
                        return
                    data = {'contribution': str(random.randint(0, 20))}
                elif p == 'Results':
                    data = {}
                else:
                    self.rec['end'] = f'unexpected@{p}'
                    break
                r2 = await self.req(c, 'POST', url, p, data=data)
                if r2 is not None and page_name(r2.url) == p and str(r2.url).split('?')[0] == url:
                    self.rec['end'] = f'stuck@{p}'
                    self.rec['errors'] += 1
                    break
                r = r2
            if self.rec['end'] is None:
                self.rec['end'] = 'deadline' if r is not None else 'request_failed'


def worker(args):
    desk, labels, idle_labels, rate, t0, deadline, think, start_index = args
    reqlog = []
    bots = [Bot(lab, lab in idle_labels, reqlog, t0, think) for lab in labels]

    async def go():
        await asyncio.gather(*(b.run(desk, (start_index[b.label]) / rate, deadline) for b in bots))
    asyncio.run(go())
    return [b.rec for b in bots], reqlog


def pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))], 1) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--desk', required=True)
    ap.add_argument('--n', type=int, required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--rate', type=float, default=4.0, help='arrivals per second')
    ap.add_argument('--idle', type=int, default=0)
    ap.add_argument('--procs', type=int, default=1)
    ap.add_argument('--think', type=float, nargs=2, default=[1.0, 3.0], help='min and max seconds of thinking per page')
    ap.add_argument('--max-seconds', type=int, default=600)
    ap.add_argument('--prefix', default='b')
    a = ap.parse_args()
    out = Path(a.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    labels = [f'{a.prefix}{i:05d}' for i in range(a.n)]
    idle = set(labels[:a.idle])
    index = {lab: i for i, lab in enumerate(labels)}
    t0 = time.time()
    jobs = [(a.desk, labels[k::a.procs], idle, a.rate, t0, t0 + a.max_seconds, tuple(a.think), index)
            for k in range(a.procs)]
    if a.procs == 1:
        results = [worker(jobs[0])]
    else:
        with multiprocessing.get_context('spawn').Pool(a.procs) as pool:
            results = pool.map(worker, jobs)
    elapsed = time.time() - t0
    recs = [r for rs, _ in results for r in rs]
    reqs = [q for _, qs in results for q in qs]
    for name, rows in (('bots.csv', recs), ('requests.csv', reqs)):
        with open(out / name, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    ms = [q['ms'] for q in reqs if not q['error'] and '(reload)' not in q['page']]
    ends = {}
    for r in recs:
        ends[r['end']] = ends.get(r['end'], 0) + 1
    waits = [r['wait_group_s'] for r in recs if r['wait_group_s'] != '']
    summary = dict(n=a.n, idle=a.idle, procs=a.procs, rate=a.rate, think=a.think, elapsed_s=round(elapsed, 1),
                   ends=ends, requests=len(reqs), errors=sum(r['errors'] for r in recs),
                   ms_median=pct(ms, .5), ms_p95=pct(ms, .95), ms_max=pct(ms, 1),
                   wait_group_median_s=statistics.median(waits) if waits else None,
                   wait_group_max_s=max(waits) if waits else None,
                   hosts={h: sum(1 for r in recs if r['host'] == h) for h in sorted({r['host'] for r in recs})})
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
