"""Front desk and overview page of otree-fanout (started by "fanout.py up").

  /join?participant_label=X   send the participant to an oTree server; the same label always returns to the same one
  /room/<name>?participant_label=X   same as /join (so that ordinary oTree room links can be handed out)
  /desk                       head counts for every server (refreshes every few seconds)
  /status.json                the same as JSON

Without "labels" in the config, participants are dealt out one by one in the order of state.json.
List the conditions as A, B, ..., A, B, ... and they rotate over conditions, and over the servers of
one condition. A full server is skipped. With "labels", the label itself decides the server.
"""
import base64
import hmac
import html
import json
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fanout import MESSAGES, port_open, summarize  # noqa: E402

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
            s = summarize(INST[k])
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


def page(data):
    keys = [('assigned', 'Assigned'), ('started', 'Started'), ('playing', 'Active'), ('waiting', 'Waiting'),
            ('stale', 'Idle'), ('finished', 'Finished')]
    by_cfg = {}
    for s in data['instances']:
        c = by_cfg.setdefault(s['session_config'], {k: 0 for k, _ in keys})
        for k, _ in keys:
            c[k] += s.get(k, 0)
    th = ''.join(f'<th>{t}</th>' for _, t in keys)
    out = ['<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>otree-fanout</title>',
           '<style>body{font-family:sans-serif;margin:24px}table{border-collapse:collapse;margin-bottom:24px}'
           'td,th{border:1px solid #ccc;padding:4px 10px;text-align:right}td.l,th.l{text-align:left}'
           '.ng{background:#fdd}</style>',
           f'<h2>By session config</h2><table><tr><th class="l">Session config</th>{th}</tr>']
    for name, c in by_cfg.items():
        out.append(f'<tr><td class="l">{html.escape(name)}</td>' + ''.join(f'<td>{c[k]}</td>' for k, _ in keys) + '</tr>')
    out.append(f'</table><h2>By oTree server</h2><table><tr><th>No.</th><th class="l">Session config</th>{th}'
               '<th class="l">Current pages</th><th>Up</th></tr>')
    for s in data['instances']:
        pages = ' &nbsp; '.join(f'{html.escape(p)} {n}' for p, n in sorted(s.get('pages', {}).items()))
        ok = s['alive'] and 'error' not in s
        out.append(f'<tr class="{"" if ok else "ng"}"><td><a href="{html.escape(s["admin"])}">{s["k"]}</a></td>'
                   f'<td class="l">{html.escape(s["session_config"])}</td>'
                   + ''.join(f'<td>{s.get(k, "-")}</td>' for k, _ in keys)
                   + f'<td class="l">{pages}</td><td>{"yes" if ok else "NO"}</td></tr>')
    out.append('</table><p>Click a number to open that oTree server\'s admin pages. "Idle" = no request for 90 seconds. '
               '"Finished" = reached the last page. Refreshes every 5 seconds.</p>')
    return ''.join(out)


class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype='text/html; charset=utf-8', location=None, cookies=(), auth=False):
        body = body.encode()
        self.send_response(code)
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
        if PUBLIC and not self.authed():  # everything below is for the experimenter; ask for the password when public
            return self.send(401, 'password required', auth=True)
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
