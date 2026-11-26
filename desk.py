"""Front desk and overview page of otree-fanout (started by "fanout.py up").

  /join?participant_label=X   send the participant to an oTree server; the same label always returns to the same one
  /room/<name>?participant_label=X   same as /join (so that ordinary oTree room links can be handed out)
  /desk                       head counts for every server (refreshes every few seconds)
  /status.json                the same as JSON
  /desk/export.zip            the data of every server in one zip (always asks for the admin password)

Without "labels" in the config, participants are dealt out one by one in the order of state.json.
List the conditions as A, B, ..., A, B, ... and they rotate over conditions, and over the servers of
one condition. A full server is skipped. With "labels", the label itself decides the server.
"""
import base64
import datetime
import hmac
import html
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fanout import MESSAGES, collect_export, port_open, summarize  # noqa: E402

STATE_PATH = Path(sys.argv[1])
STATE = json.loads(STATE_PATH.read_text())
INST = {i['k']: i for i in STATE['instances']}
ORDER = [i['k'] for i in STATE['instances']]
MSG = {**MESSAGES, **STATE.get('messages', {})}
PUBLIC = (STATE.get('public_url') or '').rstrip('/')   # public address; if set, routing is done by cookie
SECURE = '; Secure' if PUBLIC.startswith('https') else ''
DB = sqlite3.connect(STATE_PATH.parent / 'desk.sqlite3', check_same_thread=False)
DB.execute('create table if not exists assign (label text primary key, k integer, seq integer, t real)')
DB.commit()
LOCK = threading.Lock()
# Routing by label ("labels" in the config): label -> oTree number. Labels not on the list are refused.
BY_LABEL = STATE.get('route') == 'label'
LABELS = {}
if BY_LABEL:
    for _i in STATE['instances']:
        for _l in Path(_i['label_file']).read_text().split():
            LABELS[_l] = _i['k']
CACHE = dict(t=0, data=None)
EXPORTING = threading.Lock()   # one download of the data at a time


def assign(label, fixed=None):
    """Give the label an oTree server (or return the one it already has). None if full.
    fixed: the server decided by the label itself."""
    with LOCK:
        row = DB.execute('select k from assign where label=?', (label,)).fetchone()
        if row:
            return row[0]
        counts = dict(DB.execute('select k, count(*) from assign group by k').fetchall())
        seq = DB.execute('select count(*) from assign').fetchone()[0]
        for step in range(len(ORDER)):
            k = fixed or ORDER[(seq + step) % len(ORDER)]
            if counts.get(k, 0) < INST[k]['n']:
                DB.execute('insert into assign values (?,?,?,?)', (label, k, seq, time.time()))
                DB.commit()
                return k
        return None


def status():
    with LOCK:
        if time.time() - CACHE['t'] < 2:
            return CACHE['data']
        counts = dict(DB.execute('select k, count(*) from assign group by k').fetchall())
    rows = []
    for k in ORDER:
        try:
            s = summarize(INST[k], count=DASH.get('count'))
        except Exception as e:  # show the page even if one database cannot be read
            s = dict(k=k, session_config=INST[k]['session_config'], error=type(e).__name__)
        s['assigned'] = counts.get(k, 0)
        s['alive'] = port_open(INST[k]['url'])   # the pgid changes on revive; the port does not
        s['admin'] = (f'/desk/open/{k}' if PUBLIC else
                      INST[k]['url'] + '/SessionMonitor/' + INST[k].get('session_code', ''))
        rows.append(s)
    data = dict(t=time.time(), instances=rows)
    with LOCK:
        CACHE.update(t=time.time(), data=data)
    return data


# Words of the overview page. [dashboard] language = "ja" in the config switches to Japanese.
WORDS = dict(
    en=dict(title='otree-fanout', at='as of {t} (refreshes every 10 seconds)', started='Started', seats='of {n} seats',
            playing='Active', waiting='On a wait page', stale='No request for 90 s', finished='Reached the last page',
            servers='oTree servers up', load='load {x}', watch='Watcher', on='running', off='NOT running',
            revived='restarted {n} times', disk='Free disk', no='No. {k}', target='target {n}', reached='target reached',
            down='NOT ANSWERING', admin='admin pages', page='Current page', people='People', round='Round',
            nobody='Nobody is on a page now.', error='database could not be read',
            export='Download the data of all servers (zip)', busy='A download is already running. Try again in a minute.'),
    ja=dict(title='実験の状況', at='{t} 時点（10秒ごとに更新）', started='開始した人', seats='席 {n}',
            playing='進行中', waiting='待機ページ', stale='90秒操作なし', finished='最後のページまで進んだ人',
            servers='動いている oTree', load='負荷 {x}', watch='見張り', on='動作中', off='止まっています',
            revived='復帰 {n} 回', disk='ディスクの空き', no='{k}番', target='目安 {n}', reached='募集を止める目安に到達',
            down='応答なし', admin='管理画面', page='いまのページ', people='人数', round='ラウンド',
            nobody='いまページにいる人はいません', error='データベースを読めません',
            export='すべての条件のデータをダウンロード（zip）', busy='ほかのダウンロードが進行中です．1分ほど待って，もう一度押してください．'))
DASH = STATE.get('dashboard', {})
W = {**WORDS.get(DASH.get('language', 'en'), WORDS['en']), **({'title': DASH['title']} if DASH.get('title') else {})}
CSS = ('body{font:15px/1.5 -apple-system,"Hiragino Sans",sans-serif;margin:16px;color:#222;background:#fafafa}'
       'h1{font-size:20px;margin:0 0 4px}.k{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}'
       '.k div{background:#fff;border:1px solid #ddd;border-radius:8px;padding:8px 14px}.k b{font-size:24px;display:block}'
       '.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:10px}'
       '.c{background:#fff;border:1px solid #ddd;border-radius:8px;padding:10px}.c h2{font-size:15px;margin:0 0 4px}'
       '.c.ng{border:2px solid #c00}table{border-collapse:collapse;width:100%;font-size:13px}'
       'td,th{padding:2px 4px;text-align:right}td:first-child,th:first-child{text-align:left}'
       '.b{height:8px;background:#e6e6e6;border-radius:4px;overflow:hidden;margin:3px 0 6px}.b div{height:100%}'
       '.w{color:#c00;font-weight:600}small{color:#777}.s span{margin-right:12px;white-space:nowrap}a{color:#0E27F5}')


def clock(t):
    """Time of day for the page; [dashboard] timezone = "Asia/Tokyo" overrides the machine's time zone."""
    if DASH.get('timezone'):
        from zoneinfo import ZoneInfo
        return datetime.datetime.fromtimestamp(t, ZoneInfo(DASH['timezone'])).strftime('%H:%M:%S')
    return time.strftime('%H:%M:%S', time.localtime(t))


def machine():
    """State of the machine and of "fanout.py watch", for the top row of the overview page."""
    run = STATE_PATH.parent
    try:
        os.kill(int((run / 'watch.pid').read_text()), 0)
        watching = True
    except (OSError, ValueError):
        watching = False
    try:
        revived = sum('running again' in line for line in open(run / 'watch.log'))
    except OSError:
        revived = 0
    return dict(load=os.getloadavg()[0], free_gb=shutil.disk_usage(run).free / 1e9, watching=watching, revived=revived)


def page(data):
    e = html.escape
    rows, target = data['instances'], DASH.get('target')
    tot = lambda key: sum(s.get(key, 0) for s in rows)   # noqa: E731
    up = sum(1 for s in rows if s['alive'] and 'error' not in s)
    m = machine()
    tile = lambda name, value, note='', bad=False: (   # noqa: E731
        f'<div>{e(name)}<b class="{"w" if bad else ""}">{value}</b>{e(note)}</div>')
    out = [f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="10">'
           f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(W["title"])}</title>'
           f'<style>{CSS}</style><h1>{e(W["title"])}</h1>'
           f'<small>{e(W["at"].format(t=clock(data["t"])))}　<a href="/desk/export.zip" target="_top">{e(W["export"])}</a>'
           f'</small><div class="k">',
           tile(W['started'], tot('started'), W['seats'].format(n=tot('slots'))),
           tile(W['playing'], tot('playing')), tile(W['waiting'], tot('waiting')), tile(W['stale'], tot('stale')),
           tile(W['finished'], tot('finished'))]
    for title in DASH.get('count', {}):
        out.append(tile(title, sum(s.get('counts', {}).get(title, 0) for s in rows)))
    out += [tile(W['servers'], f'{up} / {len(rows)}', W['load'].format(x=f'{m["load"]:.2f}'), up < len(rows)),
            tile(W['watch'], W['on'] if m['watching'] else W['off'], W['revived'].format(n=m['revived']), not m['watching']),
            tile(W['disk'], f'{m["free_gb"]:.0f} GB', bad=m['free_gb'] < 5), '</div><div class="g">']
    for s in rows:
        ok = s['alive'] and 'error' not in s
        started = s.get('started', 0)
        goal = target or s.get('slots') or 1
        hit = bool(target) and started >= target
        head = f'{e(W["no"].format(k=s["k"]))}　{e(s["session_config"])}'
        if not ok:
            head += f'　<span class="w">{e(W["down"] if not s["alive"] else W["error"])}</span>'
        line = f'{e(W["started"])} <b>{started}</b> / ' + (
            f'{e(W["target"].format(n=target))}（{e(W["seats"].format(n=s.get("slots", "-")))}）' if target
            else e(W['seats'].format(n=s.get('slots', '-'))))
        if hit:
            line += f'　<span class="w">{e(W["reached"])}</span>'
        stats = [(W['playing'], s.get('playing', 0)), (W['waiting'], s.get('waiting', 0)), (W['stale'], s.get('stale', 0)),
                 (W['finished'], s.get('finished', 0))] + list(s.get('counts', {}).items())
        out.append(f'<div class="c{"" if ok else " ng"}"><h2>{head}</h2><div>{line}</div>'
                   f'<div class="b"><div style="width:{min(100, round(100 * started / goal))}%;'
                   f'background:{"#E861C2" if hit else "#0E27F5"}"></div></div>'
                   '<div class="s">' + ''.join(f'<span>{e(n)} <b>{v}</b></span>' for n, v in stats) + '</div>')
        if s.get('pages'):
            out.append(f'<table><tr><th>{e(W["page"])}<th>{e(W["people"])}<th>{e(W["round"])}</tr>')
            for name, n in sorted(s['pages'].items(), key=lambda x: -x[1]):
                lo, hi = s.get('rounds', {}).get(name, ['', ''])
                out.append(f'<tr><td>{e(name)}<td>{n}<td>{lo if lo == hi else f"{lo}–{hi}"}</tr>')
            out.append('</table>')
        elif ok:
            out.append(f'<small>{e(W["nobody"])}</small>')
        out.append(f'<div><small><a href="{e(s["admin"])}" target="_top">{e(W["admin"])}</a></small></div></div>')
    out.append('</div>')
    return ''.join(out)


class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype='text/html; charset=utf-8', location=None, cookies=(), auth=False, filename=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Cache-Control', 'no-store')
        for cookie in cookies:
            self.send_header('Set-Cookie', cookie)
        if auth:
            self.send_header('WWW-Authenticate', 'Basic realm="otree-fanout"')
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if location:
            self.send_header('Location', location)
        self.end_headers()
        self.wfile.write(body)

    def say(self, code, key):
        """A short page for participants"""
        self.send(code, '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                        f'<body style="font-family:sans-serif;margin:2em"><p>{html.escape(MSG[key])}</p>')

    def authed(self):
        h = self.headers.get('Authorization', '')
        if not h.startswith('Basic '):
            return False
        try:
            user, _, pw = base64.b64decode(h[6:]).decode().partition(':')
        except Exception:
            return False
        return user == 'admin' and hmac.compare_digest(pw, STATE['admin_password'])

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == '/join' or u.path.startswith('/room/'):
            label = (urllib.parse.parse_qs(u.query).get('participant_label') or [''])[0]
            cookies = []
            if (BY_LABEL and label not in LABELS) or len(label) > 100:
                return self.say(403, 'invalid')
            if not label:
                # No label: issue an id and remember it in a cookie, so that reopening returns to the same seat
                m = re.search(r'(?:^|;\s*)fanout_id=([A-Za-z0-9_-]{8,40})', self.headers.get('Cookie', ''))
                label = m.group(1) if m else 'f' + secrets.token_urlsafe(9)
                cookies.append(f'fanout_id={label}; Path=/; Max-Age=86400; SameSite=Lax; HttpOnly{SECURE}')
            k = assign(label, LABELS.get(label))
            if k is None:
                return self.say(503, 'full')
            # welcome_page_ok=1 skips the "start" button page that oTree 6 shows for room links
            q = urllib.parse.urlencode({'participant_label': label, 'welcome_page_ok': 1})
            if PUBLIC:  # public: one address for everyone; the proxy in front routes by the cookie fanout_inst
                cookies.append(f'fanout_inst={k}; Path=/; Max-Age=86400; SameSite=Lax; HttpOnly{SECURE}')
            base = PUBLIC or INST[k]['url']
            return self.send(302, '', location=f"{base}/room/{INST[k].get('room', STATE['room'])}?{q}", cookies=cookies)
        if PUBLIC and u.path.startswith(('/p/', '/InitializeParticipant/')):
            # A participant page without the routing cookie (e.g. reopened in another browser): start again at the entrance
            if BY_LABEL:
                return self.say(403, 'reopen')
            return self.send(302, '', location='/join')
        if (PUBLIC or u.path == '/desk/export.zip') and not self.authed():
            # everything below is for the experimenter; ask for the password when public, and for the data always
            return self.send(401, 'password required', auth=True)
        if u.path == '/desk/export.zip':
            if not EXPORTING.acquire(blocking=False):
                return self.send(429, f'<!doctype html><meta charset="utf-8"><p>{html.escape(W["busy"])}</p>')
            try:
                t0 = time.time()
                files, n = collect_export(STATE)
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                    for name, text in files.items():
                        z.writestr(name, '\ufeff' + text)   # with a BOM, so that Excel reads the UTF-8 correctly
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} export: {n} rows, {time.time() - t0:.1f} s", flush=True)
            except Exception as err:
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} export failed: {err!r}", flush=True)
                return self.send(502, 'could not read the data from every oTree server; try again')
            finally:
                EXPORTING.release()
            return self.send(200, buf.getvalue(), 'application/zip',
                             filename=time.strftime('otree_fanout_%Y%m%d_%H%M%S.zip'))
        if u.path == '/status.json':
            return self.send(200, json.dumps(status(), ensure_ascii=False), 'application/json')
        if u.path in ('/', '/desk'):
            return self.send(200, page(status()))
        m = re.fullmatch(r'/desk/open/(\d+)', u.path)
        if m and int(m.group(1)) in INST:  # go to that oTree server's admin pages (switch the cookie, then redirect)
            k = int(m.group(1))
            return self.send(302, '', location=f"{PUBLIC or INST[k]['url']}/SessionMonitor/{INST[k].get('session_code', '')}",
                             cookies=[f'fanout_inst={k}; Path=/; Max-Age=86400; SameSite=Lax; HttpOnly{SECURE}'])
        self.send(404, 'not found')

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 512   # the default of 5 overflows when many people arrive at once


if __name__ == '__main__':
    Server((sys.argv[2], int(sys.argv[3])), H).serve_forever()
