"""Front desk and overview page of otree-fanout (started by "fanout.py up").

  /join?participant_label=X   send the participant to an oTree server; the same label always returns to the same one
  /room/<name>?participant_label=X   same as /join (so that ordinary oTree room links can be handed out)
  /desk                       head counts for every server (refreshes every few seconds)
                              and the load: CPU, memory and answer time of each server (Linux)
  /desk/inst/<k>              one row per participant of oTree server k (page, round, group, time since the last request)
  /status.json                the same as JSON
  /desk/export.zip            the data of every server in one zip (always asks for the admin password)
  /desk/sessions              create new sessions (seats per server) in the same rooms (always asks for the password)
  /desk/links                 hand out labelled links, so many per condition, as a CSV; no label twice (password)
  /desk/reset                 empty every database and start again with the same links ("fanout.py reset"; password)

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
from fanout import MESSAGES, collect_export, detail, new_session, port_open, room_session, summarize  # noqa: E402

STATE_PATH = Path(sys.argv[1])
STATE = json.loads(STATE_PATH.read_text())
INST = {i['k']: i for i in STATE['instances']}


def reload_state():
    """Take state.json again (after new sessions were created on the sessions page)."""
    STATE.update(json.loads(STATE_PATH.read_text()))   # in place: other requests are reading these at the same time
    INST.update({i['k']: i for i in STATE['instances']})
    CACHE['t'] = 0
    CACHE_D.clear()
ORDER = [i['k'] for i in STATE['instances']]
MSG = {**MESSAGES, **STATE.get('messages', {})}
PUBLIC = (STATE.get('public_url') or '').rstrip('/')   # public address; if set, routing is done by cookie
SECURE = '; Secure' if PUBLIC.startswith('https') else ''
DB = sqlite3.connect(STATE_PATH.parent / 'desk.sqlite3', check_same_thread=False)
DB.execute('create table if not exists assign (label text primary key, k integer, seq integer, t real)')
# assignments of earlier sessions (moved here when a new session is created on that server)
DB.execute('create table if not exists assign_old (label text, k integer, seq integer, t real, session text)')
# links handed out on the links page (a label is never handed out twice)
DB.execute('create table if not exists issued (label text primary key, k integer, t real, batch text)')
# links handed out for an earlier session (moved here when a new session is created; the links page starts again)
DB.execute('create table if not exists issued_old (label text, k integer, t real, batch text, session text)')
DB.commit()
LINKS_DIR = STATE_PATH.parent / 'links'
CREATING = threading.Lock()   # one round of new sessions at a time
LOCK = threading.Lock()
# Routing by label ("labels" in the config): label -> oTree number. Labels not on the list are refused.
BY_LABEL = STATE.get('route') == 'label'
LABELS = {}
if BY_LABEL:
    for _i in STATE['instances']:
        for _l in Path(_i['label_file']).read_text().split():
            LABELS[_l] = _i['k']
CACHE = dict(t=0, data=None)
CACHE_D = {}   # oTree number -> (time, rows of the per-participant page)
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
        try:   # the session the room leads to; it changes if a session is created again on the admin pages
            s['room_session'] = room_session(INST[k])
        except Exception:
            s['room_session'] = INST[k].get('session_code')
        s['alive'] = port_open(INST[k]['url'])   # the pgid changes on revive; the port does not
        s['admin'] = (f'/desk/open/{k}' if PUBLIC else
                      INST[k]['url'] + '/SessionMonitor/' + INST[k].get('session_code', ''))
        rows.append(s)
    data = dict(t=time.time(), instances=rows, reset=STATE.get('reset_id', ''))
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
            moved='The room leads to another session ({c}), not to the one started here ({r}). It was probably created '
                  'again on the admin pages. The numbers below are for {r}.',
            noroom='No session is linked to the room (it was probably deleted on the admin pages).',
            export='Download the data of all servers (zip, wide and long)', busy='A download is already running. Try again in a minute.',
            each='each participant', back='all servers', notyet='Seats not started', label='Label', state='State',
            app='App', group='Group', onpage='On this page', idle='Last request', ago='{t} ago', progress='Progress',
            marks='Marks', sort='Order', s_watch='needs attention first', s_label='label', s_page='progress',
            s_group='group', members='People', longest='Longest without a request', groups='Groups',
            apps='Apps (people who have not reached the last page)', participants='Participants who have started', nostart='Nobody has started yet.',
            st=dict(playing='active', waiting='wait page', stale='no request', finished='last page'),
            sessions='Create new sessions',
            s_intro='Each checked oTree server gets a new session of its own config, in its room, with the number of seats '
                    'entered. The room links stay the same and lead to the new session. The old session and its data stay '
                    'in the database, and the export keeps them.',
            s_cond='Config', s_now='Session now', s_seats='Seats now', s_active='Still in progress', s_new='New seats',
            s_make='Create', s_link='Room link', s_go='Create the checked sessions',
            s_force='Create even where people are still in progress. They can finish in the old session, but anyone '
                    'who opens the room link again starts over in the new one.',
            s_done='oTree {k}: new session {c} with {n} seats.',
            s_skip='oTree {k}: not created; {a} people are still in progress (tick the box at the bottom to create anyway).',
            s_fail='oTree {k}: oTree did not create the session: {m}',
            s_bad='oTree {k}: the number of seats must be a whole number from 1 to 10000.',
            s_none='Nothing was checked.', s_busy='Sessions are being created from another page. Try again in a moment.',
            s_mult='oTree makes groups, so the number of seats usually has to be a multiple of the group size.',
            links='Participant links',
            l_intro='Enter how many links each condition needs. Each link carries its own label, and the label decides the '
                    'condition (the room in the link is that condition\'s room). Labels that were already handed out or used '
                    'in the current sessions are skipped, so no label is handed out twice. After new sessions are created or the '
                    'databases are emptied, the same links are used again, and this page starts again from the first label. '
                    'The list downloads as a CSV and is also kept below.',
            l_head='condition_no,condition,room,label,link', l_room='Room', l_total='Labels', l_used='Used', l_issued='Handed out', l_next='Next label', l_count='New links',
            l_go='Make the links (CSV)', l_none='Enter a number for at least one condition.',
            l_bad='No. {k}: the number of links must be a whole number from 0 to 100000.',
            l_short='No. {k}: only {m} unused labels are left; nothing was made.', l_past='Lists made so far',
            l_nolabel='This run has no labels ("labels" in the config), so there are no per-person links. '
                      'Everyone uses the entrance: {u}',
            reset='Empty the databases',
            r_intro='Stops every oTree server, empties its database, and starts it again with a new session of the same '
                    'config, the same number of seats and the same room. The links handed out work again from the start. '
                    'Nothing is deleted: the old run folder is moved aside, and every database that has participants is '
                    'copied first. The password stays the same. The watcher keeps running. It takes about {s} seconds; '
                    'participants who open a link meanwhile see the "restarting" page.',
            r_word='empty', r_type='To go ahead, type {w} in the box.', r_go='Empty the databases and start again',
            r_force='Go ahead even if people are on a page now (they lose their place).',
            r_now='People on a page now (active or on a wait page)', r_bad='The word in the box was not {w}; nothing was done.',
            r_busy='{a} people are on a page now; nothing was done. Tick the box to go ahead anyway.',
            r_cfg='The config could not be read, so nothing was stopped: {m}',
            r_nocfg='This run does not know its config file. Run "fanout.py desk <config>" once, then come back.',
            r_running='A reset is already running.',
            r_wait='Emptying the databases and starting again. This page moves to the overview by itself when it is done.',
            r_slow='This is taking longer than expected. The log is {f} on the server.',
            r_last='Last reset: {t}',
            l_load='Load', l_wait='The first reading comes in a few seconds.', l_linux='The load is shown on Linux only.',
            l_note='Answer: if it goes over 1 second, that condition is crowded (participants wait). CPU: one oTree can '
                   'use at most one core (100%); near 100% it cannot go any faster. Crowded rows turn red. '
                   'Readings every 5 seconds; "highest" and "slowest" are over the last 5 minutes.',
            l_levels='The bar turns yellow from {y}% and red from {r}%.',
            l_what='Part', l_cpu='CPU now', l_peak='CPU highest', l_mem='Memory', l_ms='Answer now', l_mspeak='Answer slowest',
            l_db='Database (PostgreSQL)', l_desk='Front desk and this page', l_web='Web server (Caddy)',
            l_cores='Each core', l_core='core {c}', l_cpeak='highest {p}',
            l_noans='no answer', cpu_all='CPU of the machine', mem_all='Memory in use',
            cpu_note='highest in 5 min {p}'),
    ja=dict(title='実験の状況', at='{t} 時点（10秒ごとに更新）', started='開始した人', seats='席 {n}',
            playing='進行中', waiting='待機ページ', stale='90秒操作なし', finished='最後のページまで進んだ人',
            servers='動いている oTree', load='負荷 {x}', watch='見張り', on='動作中', off='止まっています',
            revived='復帰 {n} 回', disk='ディスクの空き', no='{k}番', target='目安 {n}', reached='募集を止める目安に到達',
            down='応答なし', admin='管理画面', page='いまのページ', people='人数', round='ラウンド',
            nobody='いまページにいる人はいません', error='データベースを読めません',
            moved='部屋が別のセッション {c} に付いています（記録は {r}）．管理画面で作り直された可能性があります．下の数字は {r} の分です．',
            noroom='部屋にセッションが付いていません（管理画面で消された可能性があります）．',
            export='すべての条件のデータをダウンロード（zip・wide と long）', busy='ほかのダウンロードが進行中です．1分ほど待って，もう一度押してください．',
            each='参加者ごと', back='全体に戻る', notyet='未開始の席', label='ラベル', state='状態',
            app='アプリ', group='グループ', onpage='このページにいる時間', idle='最後の通信', ago='{t} 前', progress='進み具合',
            marks='印', sort='並び順', s_watch='注意が要る順', s_label='ラベル', s_page='進み具合',
            s_group='グループ', members='人数', longest='通信がない最長の時間', groups='グループごと',
            apps='アプリごと（最後のページに着いていない人）', participants='開始した参加者', nostart='まだ誰も開始していません',
            st=dict(playing='進行中', waiting='待機ページ', stale='操作なし', finished='最後のページ'),
            sessions='セッションを作り直す',
            s_intro='印を付けた oTree に，その条件の新しいセッションを，入れた席の数で部屋に作ります．部屋のリンクは同じままで，'
                    '新しいセッションにつながります．前のセッションとそのデータはデータベースに残り，書き出しにも入ります．',
            s_cond='条件', s_now='いまのセッション', s_seats='いまの席', s_active='途中の人', s_new='新しい席の数',
            s_make='作る', s_link='部屋のリンク', s_go='印を付けたセッションを作る',
            s_force='途中の人がいても作る．途中の人は前のセッションで最後まで進めますが，部屋のリンクを開き直した人は新しいセッションで最初からになります．',
            s_done='{k}番：新しいセッション {c} を {n} 席で作りました．',
            s_skip='{k}番：作っていません．途中の人が {a} 人います（それでも作るときは，下の欄に印を付けてください）．',
            s_fail='{k}番：oTree がセッションを作りませんでした：{m}',
            s_bad='{k}番：席の数は1から10000までの整数で入れてください．',
            s_none='印が付いていません．', s_busy='ほかの画面でセッションを作っています．少し待ってから，もう一度押してください．',
            s_mult='oTree はグループを作るので，席の数はふつう1グループの人数の倍数にします．',
            links='参加者用リンク',
            l_intro='条件ごとに要るリンクの本数を入れてください．リンクには1本ずつ別のラベルが付き，どの条件に入るかはラベルで決まります'
                    '（リンクの部屋はその条件の部屋です）．いまのセッションで出したラベルと使われたラベルは飛ばすので，同じラベルを二度出すことはありません．'
                    'セッションを作り直したときと，データベースを空にしたときは，同じリンクをまた使うので，最初のラベルから出し直します．'
                    '一覧は CSV でダウンロードされ，下にも残ります．',
            l_head='条件の番号,条件,部屋,ラベル,リンク', l_room='部屋', l_total='ラベル', l_used='使われた', l_issued='出した', l_next='次のラベル', l_count='出す本数',
            l_go='リンクを作る（CSV）', l_none='どれかの条件に本数を入れてください．',
            l_bad='{k}番：本数は0から100000までの整数で入れてください．',
            l_short='{k}番：使っていないラベルが {m} 本しか残っていません．作っていません．', l_past='これまでに作った一覧',
            l_nolabel='この実験はラベルを使っていない（設定に labels がない）ので，1人ずつのリンクはありません．'
                      '全員が入口 {u} を使います．',
            reset='データベースを空にする',
            r_intro='すべての oTree を止めてデータベースを空にし，同じ条件・同じ席の数・同じ部屋の新しいセッションで立ち上げ直します．'
                    '配ったリンクは，また最初から使えます．何も消しません：前の run フォルダは脇に移し，参加者のいるデータベースは先に写しをとります．'
                    'パスワードは変わりません．見張りは動いたままです．{s}秒ほどかかり，その間にリンクを開いた人には「立ち上げ直し中」のページが出ます．',
            r_word='空にする', r_type='進めるときは，欄に「{w}」と入れてください．', r_go='データベースを空にして立ち上げ直す',
            r_force='いまページにいる人がいても進める（その人は続きができなくなります）．',
            r_now='いまページにいる人（進行中・待機ページ）', r_bad='欄の言葉が「{w}」ではありませんでした．何もしていません．',
            r_busy='いまページにいる人が {a} 人います．何もしていません．それでも進めるときは，下の欄に印を付けてください．',
            r_cfg='設定ファイルを読めなかったので，何も止めていません：{m}',
            r_nocfg='この run は設定ファイルの場所を知りません．一度「fanout.py desk <設定>」を実行してから，もう一度開いてください．',
            r_running='ほかの画面からすでに空にしています．',
            r_wait='データベースを空にして立ち上げ直しています．終わると，このページは自動で全体の画面に移ります．',
            r_slow='思ったより時間がかかっています．記録はサーバーの {f} にあります．',
            r_last='前に空にした時刻：{t}',
            l_load='負荷', l_wait='数秒後に最初の値が出ます．', l_linux='負荷は Linux でだけ表示します．',
            l_note='応答：1秒を超えたら，その条件は混んでいます（参加者が待たされます）．'
                   'CPU：1つの oTree はコア1個分（100%）までしか使えません．100%に近いと，それ以上速くなりません．'
                   '混んでいる行は赤字になります．5秒ごとに測り，「最大」「最も遅い」は直近5分の値です．',
            l_levels='棒は {y}% から黄色，{r}% から赤になります．',
            l_what='部分', l_cpu='CPU いま', l_peak='CPU 最大', l_mem='メモリ', l_ms='応答 いま', l_mspeak='応答 最も遅い',
            l_db='データベース（PostgreSQL）', l_desk='案内係とこの画面', l_web='Web サーバー（Caddy）',
            l_cores='コアごと', l_core='コア {c}', l_cpeak='最大 {p}',
            l_noans='応答なし', cpu_all='機械全体の CPU', mem_all='使っているメモリ',
            cpu_note='5分の最大 {p}'))
DASH = STATE.get('dashboard', {})
W = {**WORDS.get(DASH.get('language', 'en'), WORDS['en']), **({'title': DASH['title']} if DASH.get('title') else {})}
CSS = ('body{font:15px/1.5 -apple-system,"Hiragino Sans",sans-serif;margin:16px;color:#222;background:#fff}'
       'h1{font-size:20px;margin:0 0 4px}.k{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}'
       '.k div,.c,.d{background:#fff;border:1px solid #e2e2e2;border-radius:8px;box-shadow:0 1px 2px rgba(0,0,0,.05)}'
       '.k div{padding:8px 14px}.k b{font-size:24px;display:block}'
       '.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:10px}'
       '.c{padding:10px}.c h2{font-size:15px;margin:0 0 4px}'
       '.c.ng{border:2px solid #c0352b}table{border-collapse:collapse;width:100%;font-size:13px}'
       'td,th{padding:2px 4px;text-align:right}td:first-child,th:first-child{text-align:left}'
       '.b{height:8px;background:#eee;border-radius:4px;overflow:hidden;margin:3px 0 6px}.b div{height:100%}'
       '.w{color:#c0352b;font-weight:600}small{color:#777}.s{display:flex;flex-wrap:wrap}.s span{margin-right:12px;white-space:nowrap}'
       'a{color:#222;text-decoration:underline}'   # colour is kept for warnings only
       'a.btn{display:inline-block;padding:5px 14px;border:1px solid #999;border-radius:6px;background:#fff;'
       'text-decoration:none;font-size:13px;font-weight:600;margin:6px 4px 0 0}a.btn:hover{background:#f2f2f2}'
       '.d{padding:10px;margin:10px 0;overflow-x:auto}'
       '.d h2{font-size:15px;margin:0 0 6px}.d td,.d th{text-align:left;padding:3px 8px;white-space:nowrap}'
       '.d th{border-bottom:1px solid #ddd;color:#666}.d td.n,.d th.n{text-align:right}.d tr.fin td{color:#999}'
       '.cores{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:6px;margin:4px 0 10px}'
       '.cores>div{border:1px solid #e2e2e2;border-radius:6px;padding:4px 8px;font-size:13px}.cores b{float:right}'
       '.cores .b{margin:4px 0 2px}.cores .b div{background:#8c959f}'
       '.cores .mid{border:2px solid #d4a017;background:#fff8e1}.cores .mid .b div{background:#d4a017}.cores .mid b{color:#8a6100}'
       '.cores .hi{border:2px solid #c0352b;background:#fdecea}.cores .hi .b div{background:#c0352b}.cores .hi b{color:#c0352b}')
BAR, BAR_HIT = '#555b63', '#1f2328'   # progress bar: below the target / target reached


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


# Load: a thread reads /proc every LOAD_EVERY seconds (Linux only) and times one small request to each oTree.
LOAD_EVERY, LOAD_KEEP = 5, 60   # 60 readings = the last 5 minutes
LOAD = dict(now=None, hist=[])
CORE_YELLOW, CORE_RED = 60, 80   # a core's bar turns yellow, then red, from these percentages


def read_procs():
    """pid -> (process group, CPU ticks so far, memory in bytes, name), for every process that is still running."""
    size, out = os.sysconf('SC_PAGE_SIZE'), {}
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        try:
            with open(f'/proc/{d}/stat') as f:
                s = f.read()
        except OSError:
            continue
        f = s[s.rindex(')') + 2:].split()   # fields after the name: state, ppid, pgrp, ... utime (12), stime (13), ..., rss (22)
        if f[0] != 'Z':
            out[int(d)] = (int(f[2]), int(f[11]) + int(f[12]), int(f[21]) * size, s[s.index('(') + 1:s.rindex(')')])
    return out


def read_cpu():
    """(busy, total) CPU ticks: first of the whole machine, then of each core (cpu0, cpu1, ...)."""
    out = []
    with open('/proc/stat') as f:
        for line in f:
            if not line.startswith('cpu'):
                break
            v = [int(x) for x in line.split()[1:9]]
            out.append((sum(v) - v[3] - v[4], sum(v)))
    return out


def read_mem():
    """(used, total) memory in bytes."""
    m = {}
    with open('/proc/meminfo') as f:
        for line in f:
            name, value = line.split(':', 1)
            m[name] = int(value.split()[0]) * 1024
    return m['MemTotal'] - m.get('MemAvailable', m['MemFree']), m['MemTotal']


def answer_ms(url, key):
    """How long one small request to this oTree takes (what a participant waits, at the least); None = no answer in 5 s."""
    import urllib.request
    t0 = time.time()
    try:
        urllib.request.urlopen(urllib.request.Request(url + '/api/otree_version', headers={'otree-rest-key': key}),
                               timeout=5).read()
    except Exception:
        return None
    return (time.time() - t0) * 1000


def load_loop():
    tick = os.sysconf('SC_CLK_TCK')
    before = None
    while True:
        try:
            t, procs, cpu = time.time(), read_procs(), read_cpu()
            try:
                st = json.loads(STATE_PATH.read_text())   # the process groups change when the watcher restarts a server
            except (OSError, ValueError):
                st = STATE
            groups = {('k', i['k']): i.get('pgid') for i in st['instances']}
            groups[('desk', 0)] = os.getpgrp()
            ms = {}
            threads = [threading.Thread(target=lambda i=i: ms.__setitem__(i['k'], answer_ms(i['url'], st['rest_key'])))
                       for i in st['instances']]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            if before:
                bt, bprocs, bcpu = before
                ncores = os.cpu_count() or 1
                use = lambda pids: sum(procs[p][1] - bprocs[p][1] for p in pids if p in bprocs) / tick / (t - bt) * 100  # noqa: E731
                rows, seen = {}, set()
                for key, pgid in groups.items():
                    pids = [p for p, v in procs.items() if v[0] == pgid]
                    seen.update(pids)
                    rows[key] = dict(cpu=use(pids), mem=sum(procs[p][2] for p in pids), ms=ms.get(key[1]) if key[0] == 'k' else None)
                for key, names in ((('db', 0), ('postgres',)), (('web', 0), ('caddy',))):
                    pids = [p for p, v in procs.items() if v[3].startswith(names) and p not in seen]
                    seen.update(pids)
                    rows[key] = dict(cpu=use(pids), mem=sum(procs[p][2] for p in pids), ms=None)
                used, total = read_mem()
                pct = [(a[0] - b[0]) / max(1, a[1] - b[1]) * 100 for a, b in zip(cpu, bcpu)]
                now = dict(t=t, cores=ncores, cpu=pct[0], per_core=pct[1:], mem_used=used, mem_total=total, rows=rows)
                with LOCK:
                    LOAD['now'] = now
                    LOAD['hist'] = (LOAD['hist'] + [now])[-LOAD_KEEP:]
            before = (t, procs, cpu)
        except Exception as err:   # the page must go on even if /proc cannot be read
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} load reading failed: {err!r}", flush=True)
        time.sleep(LOAD_EVERY)


def load_json():
    """The load for /status.json (keys as strings)."""
    with LOCK:
        now = LOAD['now']
    if not now:
        return None
    return {**{k: v for k, v in now.items() if k != 'rows'}, 'rows': {f'{a}{b or ""}': v for (a, b), v in now['rows'].items()}}


def peak(key, field):
    """The highest value of the last 5 minutes."""
    with LOCK:
        values = [h['rows'][key][field] if key else h[field] for h in LOAD['hist'] if not key or key in h['rows']]
    values = [v for v in values if v is not None]
    return max(values) if values else None


def core_peaks():
    """The highest use of each core over the last 5 minutes."""
    with LOCK:
        hist = [h['per_core'] for h in LOAD['hist']]
    return [max(c) for c in zip(*hist)] if hist else []


def ms_text(v):
    return W['l_noans'] if v is None else f'{v:.0f} ms' if v < 1000 else f'{v / 1000:.1f} s'


def load_section(e):
    """Table of the load: the machine, each oTree, the database, the front desk."""
    with LOCK:
        now = LOAD['now']
    if not now:
        return f'<div class="d"><h2>{e(W["l_load"])}</h2><small>{e(W["l_wait"] if sys.platform.startswith("linux") else W["l_linux"])}</small></div>'
    gb = lambda b: f'{b / 1e9:.1f} GB' if b >= 1e9 else f'{b / 1e6:.0f} MB'   # noqa: E731
    out = [f'<div class="d"><h2>{e(W["l_load"])}</h2><small>{e(W["l_note"].format(n=now["cores"]))}</small>'
           f'<h2 style="margin-top:8px">{e(W["l_cores"])}</h2><div class="cores">']
    for c, (v, p) in enumerate(zip(now['per_core'], core_peaks())):
        level = 'hi' if v >= CORE_RED else 'mid' if v >= CORE_YELLOW else ''
        out.append(f'<div class="{level}"><span>{e(W["l_core"].format(c=c))}</span><b>{v:.0f}%</b>'
                   f'<div class="b"><div style="width:{max(2, min(100, round(v)))}%"></div></div>'
                   f'<small>{e(W["l_cpeak"].format(p=f"{p:.0f}%"))}</small></div>')
    out.append(f'</div><small>{e(W["l_levels"].format(y=CORE_YELLOW, r=CORE_RED))}</small>'
               f'<table><tr><th>{e(W["l_what"])}<th class="n">{e(W["l_cpu"])}'
               f'<th class="n">{e(W["l_peak"])}<th class="n">{e(W["l_mem"])}<th class="n">{e(W["l_ms"])}'
               f'<th class="n">{e(W["l_mspeak"])}</tr>')
    names = {('k', k): f'{W["no"].format(k=k)}　{INST[k]["session_config"]}' for k in ORDER}
    names.update({('db', 0): W['l_db'], ('desk', 0): W['l_desk'], ('web', 0): W['l_web']})
    for key, name in names.items():
        r = now['rows'].get(key)
        if not r:
            continue
        hot = key[0] == 'k' and (r['cpu'] >= 80 or r['ms'] is None or r['ms'] >= 1000)
        p, mp = peak(key, 'cpu'), peak(key, 'ms') if key[0] == 'k' else None
        out.append(f'<tr{" class=w" if hot else ""}><td>{e(name)}<td class="n">{r["cpu"]:.0f}%<td class="n">'
                   f'{"" if p is None else f"{p:.0f}%"}<td class="n">{gb(r["mem"])}<td class="n">'
                   f'{ms_text(r["ms"]) if key[0] == "k" else ""}<td class="n">{ms_text(mp) if mp is not None else ""}</tr>')
    out.append('</table></div>')
    return ''.join(out)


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
           f'<small>{e(W["at"].format(t=clock(data["t"])))}</small>　'
           f'<a class="btn" href="/desk/export.zip" target="_top">{e(W["export"])}</a>'
           f'<a class="btn" href="/desk/sessions" target="_top">{e(W["sessions"])}</a>'
           f'<a class="btn" href="/desk/links" target="_top">{e(W["links"])}</a>'
           f'<a class="btn" href="/desk/reset" target="_top">{e(W["reset"])}</a><div class="k">',
           tile(W['started'], tot('started'), W['seats'].format(n=tot('slots'))),
           tile(W['playing'], tot('playing')), tile(W['waiting'], tot('waiting')), tile(W['stale'], tot('stale')),
           tile(W['finished'], tot('finished'))]
    for title in DASH.get('count', {}):
        out.append(tile(title, sum(s.get('counts', {}).get(title, 0) for s in rows)))
    out += [tile(W['servers'], f'{up} / {len(rows)}', W['load'].format(x=f'{m["load"]:.2f}'), up < len(rows)),
            tile(W['watch'], W['on'] if m['watching'] else W['off'], W['revived'].format(n=m['revived']), not m['watching']),
            tile(W['disk'], f'{m["free_gb"]:.0f} GB', bad=m['free_gb'] < 5)]
    with LOCK:
        now = LOAD['now']
    if now:
        p = peak(None, 'cpu')
        out += [tile(W['cpu_all'], f'{now["cpu"]:.0f}%', W['cpu_note'].format(p=f'{p:.0f}%'), now['cpu'] >= 80),
                tile(W['mem_all'], f'{now["mem_used"] / 1e9:.1f} GB', f' / {now["mem_total"] / 1e9:.0f} GB',
                     now['mem_used'] >= 0.9 * now['mem_total'])]
    out.append('</div><div class="g">')
    for s in rows:
        ok = s['alive'] and 'error' not in s
        rec, now_in = INST[s['k']].get('session_code'), s.get('room_session', INST[s['k']].get('session_code'))
        moved = ok and now_in != rec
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
        warn = (f'<div class="w">{e(W["moved"].format(c=now_in, r=rec) if now_in else W["noroom"])}</div>' if moved else '')
        out.append(f'<div class="c{"" if ok and not moved else " ng"}"><h2>{head}</h2>{warn}<div>{line}</div>'
                   f'<div class="b"><div style="width:{min(100, round(100 * started / goal))}%;'
                   f'background:{BAR_HIT if hit else BAR}"></div></div>'
                   '<div class="s">' + ''.join(f'<span>{e(n)} <b>{v}</b></span>' for n, v in stats) + '</div>')
        if s.get('pages'):
            out.append(f'<table><tr><th>{e(W["page"])}<th>{e(W["people"])}<th>{e(W["round"])}</tr>')
            for name, n in sorted(s['pages'].items(), key=lambda x: -x[1]):
                lo, hi = s.get('rounds', {}).get(name, ['', ''])
                out.append(f'<tr><td>{e(name)}<td>{n}<td>{lo if lo == hi else f"{lo}–{hi}"}</tr>')
            out.append('</table>')
        elif ok:
            out.append(f'<small>{e(W["nobody"])}</small>')
        out.append(f'<div><a class="btn" href="/desk/inst/{s["k"]}" target="_top">{e(W["each"])}</a>'
                   f'<a class="btn" href="{e(s["admin"])}" target="_top">{e(W["admin"])}</a></div></div>')
    out.append('</div>')
    out.append(load_section(e))
    return ''.join(out)


def span(sec):
    """Seconds as m:ss (or h:mm:ss)."""
    if sec is None:
        return ''
    sec = max(0, int(sec))
    return f'{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}' if sec >= 3600 else f'{sec // 60}:{sec % 60:02d}'


def one(k):
    """Rows of the per-participant page of oTree server k (read at most every 2 seconds)."""
    with LOCK:
        got = CACHE_D.get(k)
        if got and time.time() - got[0] < 2:
            return got[1]
    d = detail(INST[k], count=DASH.get('count'), columns=DASH.get('columns'))
    with LOCK:
        CACHE_D[k] = (time.time(), d)
    return d


SORTS = dict(watch=lambda r: (['stale', 'waiting', 'playing', 'finished'].index(r['state']), -(r['idle'] or 0)),
             label=lambda r: r['label'],
             page=lambda r: (r['index'] or 0, r['label']),
             group=lambda r: (r['app'], r['group'] is None, r['group'] or 0, r['member'] or 0))


def page_one(k, sort):
    e = html.escape
    cut = lambda x: e(str(x)[:60])   # noqa: E731  (labels and participant.vars come from outside)
    sort = sort if sort in SORTS else 'watch'
    head = (f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="10">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(W["title"])}</title>'
            f'<style>{CSS}</style><h1>{e(W["no"].format(k=k))}　{e(INST[k]["session_config"])}</h1>')
    links = f'<a class="btn" href="/desk" target="_top">{e(W["back"])}</a>' + (
        f'<a class="btn" href="/desk/open/{k}" target="_top">{e(W["admin"])}</a>' if PUBLIC else '')
    try:
        d = one(k)
    except Exception as err:  # show the page even if the database cannot be read
        return head + f'{links}<p class="w">{e(W["error"])}（{e(type(err).__name__)}）</p>'
    s, rows = d['summary'], sorted(d['rows'], key=SORTS[sort])
    tile = lambda name, value: f'<div>{e(name)}<b>{value}</b></div>'   # noqa: E731
    out = [head, f'<small>{e(W["at"].format(t=clock(d["t"])))}</small>　{links}<div class="k">',
           tile(W['started'], s['started']), tile(W['playing'], s['playing']), tile(W['waiting'], s['waiting']),
           tile(W['stale'], s['stale']), tile(W['finished'], s['finished'])]
    out += [tile(title, n) for title, n in s['counts'].items()]
    out += [tile(W['notyet'], s['slots'] - s['started']), '</div>']
    if not rows:
        return ''.join(out) + f'<p><small>{e(W["nostart"])}</small></p>'
    apps = {}   # app -> people in each state (those who have not reached the last page), in the order of the pages
    for r in sorted(d['rows'], key=lambda r: r['index'] or 0):
        if r['state'] != 'finished':
            apps.setdefault(r['app'], dict(playing=0, waiting=0, stale=0))[r['state']] += 1
    if apps:
        out.append(f'<div class="d"><h2>{e(W["apps"])}</h2><table><tr><th>{e(W["app"])}<th class="n">{e(W["people"])}'
                   f'<th class="n">{e(W["playing"])}<th class="n">{e(W["waiting"])}<th class="n">{e(W["stale"])}</tr>')
        for app, n in apps.items():
            out.append(f'<tr><td>{cut(app)}<td class="n">{sum(n.values())}<td class="n">{n["playing"]}'
                       f'<td class="n">{n["waiting"]}<td class="n{" w" if n["stale"] else ""}">{n["stale"]}</tr>')
        out.append('</table></div>')
    if d['grouped']:   # one row per group of the app and round its members are in now
        groups = {}
        for r in rows:
            if r['group'] is not None and r['state'] != 'finished':
                groups.setdefault((r['app'], r['group']), []).append(r)
        if groups:
            out.append(f'<div class="d"><h2>{e(W["groups"])}</h2><table><tr><th>{e(W["app"])}<th class="n">{e(W["group"])}'
                       f'<th class="n">{e(W["members"])}<th class="n">{e(W["round"])}<th>{e(W["page"])}'
                       f'<th class="n">{e(W["longest"])}</tr>')
            for (app, g), members in sorted(groups.items()):
                lo, hi = min(m['round'] for m in members), max(m['round'] for m in members)
                pages = {}
                for m in members:
                    pages[m['page']] = pages.get(m['page'], 0) + 1
                worst = max((m['idle'] or 0) for m in members)
                bad = any(m['state'] == 'stale' for m in members)
                out.append(f'<tr><td>{cut(app)}<td class="n">{g}<td class="n">{len(members)}'
                           f'<td class="n">{lo if lo == hi else f"{lo}–{hi}"}'
                           f'<td>{"，".join(f"{cut(name)} {n}" for name, n in sorted(pages.items()))}'
                           f'<td class="n{" w" if bad else ""}">{span(worst)}</tr>')
            out.append('</table></div>')
    extra = list(DASH.get('columns', {}))
    order = '　'.join(f'<b>{e(W["s_" + key])}</b>' if key == sort else
                      f'<a href="/desk/inst/{k}?sort={key}">{e(W["s_" + key])}</a>' for key in SORTS)
    out.append(f'<div class="d"><h2>{e(W["participants"])}　<small>{e(W["sort"])}：{order}</small></h2><table><tr>'
               f'<th>{e(W["label"])}<th>{e(W["state"])}<th>{e(W["app"])}<th>{e(W["page"])}<th class="n">{e(W["round"])}'
               + (f'<th class="n">{e(W["group"])}' if d['grouped'] else '') +
               f'<th class="n">{e(W["onpage"])}<th class="n">{e(W["idle"])}<th class="n">{e(W["progress"])}'
               + (f'<th>{e(W["marks"])}' if s['counts'] else '') + ''.join(f'<th>{cut(t)}' for t in extra) + '</tr>')
    for r in rows:
        fin, stale = r['state'] == 'finished', r['state'] == 'stale'
        out.append(f'<tr class="{"fin" if fin else ""}"><td>{cut(r["label"] or r["code"])}'
                   f'<td class="{"w" if stale else ""}">{e(W["st"][r["state"]])}<td>{cut(r["app"])}<td>{cut(r["page"])}'
                   f'<td class="n">{r["round"] or ""}'
                   + (f'<td class="n">{"" if r["group"] is None else r["group"]}' if d['grouped'] else '') +
                   f'<td class="n">{"" if fin else span(r["on_page"])}'
                   f'<td class="n{" w" if stale else ""}">{e(W["ago"].format(t=span(r["idle"]))) if r["idle"] is not None else ""}'
                   f'<td class="n">{r["index"]} / {r["max_index"]}'
                   + (f'<td>{"，".join(cut(m) for m in r["marks"])}' if s['counts'] else '')
                   + ''.join(f'<td>{"" if r["extra"].get(t) is None else cut(r["extra"][t])}' for t in extra) + '</tr>')
    out.append('</table></div>')
    return ''.join(out)


LAST = dict(lines=[])   # what the last round of new sessions did (shown once on the sessions page)


def token():
    """Hidden field of the sessions form, so that another site cannot make the browser send it."""
    return hmac.new(STATE['admin_password'].encode(), b'fanout-sessions', 'sha256').hexdigest()


def page_sessions():
    e = html.escape
    data = status()
    base = (PUBLIC or STATE.get('desk_url', '')).rstrip('/')
    out = [f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{e(W["sessions"])}</title><style>{CSS}input[type=number]{{width:6em}}</style>'
           f'<h1>{e(W["sessions"])}</h1><a class="btn" href="/desk" target="_top">{e(W["back"])}</a>']
    lines, LAST['lines'] = LAST['lines'], []
    if lines:
        out.append('<div class="d">' + ''.join(f'<div class="{"" if ok else "w"}">{e(t)}</div>' for ok, t in lines) + '</div>')
    out.append(f'<p>{e(W["s_intro"])}<br><small>{e(W["s_mult"])}</small></p>'
               f'<form method="post" action="/desk/sessions"><input type="hidden" name="t" value="{token()}">'
               f'<div class="d"><table><tr><th>{e(W["s_make"])}<th>{e(W["no"].format(k=""))}<th>{e(W["s_cond"])}'
               f'<th>{e(W["s_now"])}<th class="n">{e(W["s_seats"])}<th class="n">{e(W["started"])}'
               f'<th class="n">{e(W["s_active"])}<th>{e(W["s_new"])}<th>{e(W["s_link"])}</tr>')
    for s in data['instances']:
        k, i = s['k'], INST[s['k']]
        active = s.get('started', 0) - s.get('finished', 0)
        link = f"{base}/room/{i.get('room', STATE['room'])}"
        out.append(f'<tr><td><input type="checkbox" name="make" value="{k}"><td>{k}<td>{e(i["session_config"])}'
                   f'<td>{e(i.get("session_code", ""))}<td class="n">{s.get("slots", "-")}<td class="n">{s.get("started", "-")}'
                   f'<td class="n{" w" if active else ""}">{active}'
                   f'<td><input type="number" name="n{k}" min="1" max="10000" value="{i["n"]}">'
                   f'<td><small>{e(link)}</small></tr>')
    out.append(f'</table></div><p><label><input type="checkbox" name="force" value="1"> {e(W["s_force"])}</label></p>'
               f'<p><button type="submit" style="padding:6px 16px;font-weight:600">{e(W["s_go"])}</button></p></form>')
    return ''.join(out)


def create_sessions(form):
    """Create the sessions asked for on the sessions page. Returns [(ok, line)] for the page."""
    import urllib.error
    if not CREATING.acquire(blocking=False):
        return [(False, W['s_busy'])]
    try:
        reload_state()
        data = {s['k']: s for s in status()['instances']}
        lines = []
        for k in sorted({int(v) for v in form.get('make', []) if v.isdigit() and int(v) in INST}):
            raw = (form.get(f'n{k}') or [''])[0].strip()
            if not raw.isdigit() or not 1 <= int(raw) <= 10000:
                lines.append((False, W['s_bad'].format(k=k)))
                continue
            n, s = int(raw), data.get(k, {})
            active = s.get('started', 0) - s.get('finished', 0)
            if active and not form.get('force'):
                lines.append((False, W['s_skip'].format(k=k, a=active)))
                continue
            old = INST[k].get('session_code', '')
            try:
                code = new_session(STATE_PATH, k, n)
            except urllib.error.HTTPError as err:
                msg = err.read().decode('utf-8', 'replace').strip().splitlines()
                lines.append((False, W['s_fail'].format(k=k, m=(msg[-1] if msg else str(err.code))[:300])))
                continue
            except Exception as err:
                lines.append((False, W['s_fail'].format(k=k, m=type(err).__name__)))
                continue
            with LOCK:   # seats are counted again from zero for the new session
                DB.execute('insert into assign_old select label, k, seq, t, ? from assign where k = ?', (old, k))
                DB.execute('delete from assign where k = ?', (k,))
                # the same links are used again in the new session, so the links page starts again from the first label
                DB.execute('insert into issued_old select label, k, t, batch, ? from issued where k = ?', (old, k))
                DB.execute('delete from issued where k = ?', (k,))
                DB.commit()
            line = W['s_done'].format(k=k, c=code, n=n)
            lines.append((True, line))
            with open(STATE_PATH.parent / 'sessions.log', 'a') as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} oTree {k} ({INST[k]['session_config']}): "
                        f"new session {code} with {n} seats (was {old})\n")
        reload_state()
        return lines or [(False, W['s_none'])]
    finally:
        CREATING.release()


LAST_L = dict(lines=[])   # errors of the last try on the links page (shown once)


def label_list(k):
    """The labels of oTree server k, in the order of its label file."""
    return Path(INST[k]['label_file']).read_text().split()


def taken():
    """Labels that must not be handed out again: handed out or used in the current sessions. After new sessions
    (or a reset) the same links are used again, so the links page starts again from the first label."""
    return {r[0] for r in DB.execute('select label from issued union select label from assign')}


def page_links():
    e = html.escape
    base = (PUBLIC or STATE.get('desk_url', '')).rstrip('/')
    out = [f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{e(W["links"])}</title><style>{CSS}input[type=number]{{width:6em}}</style>'
           f'<h1>{e(W["links"])}</h1><a class="btn" href="/desk" target="_top">{e(W["back"])}</a>']
    if not BY_LABEL:
        return ''.join(out) + f'<p>{e(W["l_nolabel"].format(u=base + "/join"))}</p>'
    lines, LAST_L['lines'] = LAST_L['lines'], []
    if lines:
        out.append('<div class="d">' + ''.join(f'<div class="w">{e(t)}</div>' for t in lines) + '</div>')
    with LOCK:
        gone = taken()
        issued = dict(DB.execute('select k, count(*) from issued group by k').fetchall())
        used = dict(DB.execute('select k, count(*) from assign group by k').fetchall())
    out.append(f'<p>{e(W["l_intro"])}</p><form method="post" action="/desk/links">'
               f'<input type="hidden" name="t" value="{token()}"><div class="d"><table>'
               f'<tr><th>{e(W["no"].format(k=""))}<th>{e(W["s_cond"])}<th>{e(W["l_room"])}<th class="n">{e(W["l_total"])}'
               f'<th class="n">{e(W["l_issued"])}<th class="n">{e(W["l_used"])}<th>{e(W["l_next"])}<th>{e(W["l_count"])}</tr>')
    for k in ORDER:
        labels = label_list(k)
        nxt = next((x for x in labels if x not in gone), '-')
        out.append(f'<tr><td>{k}<td>{e(INST[k]["session_config"])}<td>{e(INST[k].get("room", STATE["room"]))}'
                   f'<td class="n">{len(labels)}<td class="n">{issued.get(k, 0)}<td class="n">{used.get(k, 0)}'
                   f'<td>{e(nxt)}<td><input type="number" name="n{k}" min="0" max="100000" value="0"></tr>')
    out.append(f'</table></div><p><button type="submit" style="padding:6px 16px;font-weight:600">{e(W["l_go"])}</button></p></form>')
    past = sorted(LINKS_DIR.glob('links_*.csv'), reverse=True) if LINKS_DIR.is_dir() else []
    if past:
        out.append(f'<div class="d"><h2>{e(W["l_past"])}</h2>' + ''.join(
            f'<div><a href="/desk/links/{e(p.name)}">{e(p.name)}</a> <small>{sum(1 for _ in open(p, encoding="utf-8-sig")) - 1}</small></div>'
            for p in past) + '</div>')
    return ''.join(out)


def make_links(form):
    """Hand out new labelled links. Returns (file name, CSV text) or (None, [error lines])."""
    want, errors = {}, []
    for k in ORDER:
        raw = (form.get(f'n{k}') or ['0'])[0].strip() or '0'
        if not raw.isdigit() or int(raw) > 100000:
            errors.append(W['l_bad'].format(k=k))
        elif int(raw):
            want[k] = int(raw)
    if errors or not want:
        return None, errors or [W['l_none']]
    base = (PUBLIC or STATE.get('desk_url', '')).rstrip('/')
    with LOCK:
        gone = taken()
        picked = {}
        for k, n in want.items():
            free = [x for x in label_list(k) if x not in gone]
            if len(free) < n:
                errors.append(W['l_short'].format(k=k, m=len(free)))
            picked[k] = free[:n]
        if errors:
            return None, errors
        LINKS_DIR.mkdir(exist_ok=True)
        stem, n = time.strftime('links_%Y%m%d_%H%M%S'), 1
        name = stem + '.csv'
        while (LINKS_DIR / name).exists():   # two lists within one second
            n += 1
            name = f'{stem}_{n}.csv'
        t = time.time()
        rows = [W['l_head']]
        for k, labels in picked.items():
            room = INST[k].get('room', STATE['room'])
            for x in labels:
                DB.execute('insert into issued values (?,?,?,?)', (x, k, t, name))
                rows.append(f"{k},{INST[k]['session_config']},{room},{x},"
                            f"{base}/room/{room}?{urllib.parse.urlencode({'participant_label': x})}")
        text = '\n'.join(rows) + '\n'
        (LINKS_DIR / name).write_text('﻿' + text, encoding='utf-8')   # BOM: Excel reads the UTF-8 correctly
        DB.commit()
    with open(STATE_PATH.parent / 'links.log', 'a') as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {name}: "
                + ', '.join(f'oTree {k} {len(v)} links ({v[0]} to {v[-1]})' for k, v in picked.items()) + '\n')
    return name, text


LAST_R = dict(lines=[])   # why the last reset was not started (shown once)
RESETTING = threading.Lock()


def reset_log():
    run = STATE_PATH.parent
    return run.with_name(run.name + '_reset.log')   # outside the run folder, which the reset moves aside


def page_reset():
    e = html.escape
    out = [f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{e(W["reset"])}</title><style>{CSS}</style>'
           f'<h1>{e(W["reset"])}</h1><a class="btn" href="/desk" target="_top">{e(W["back"])}</a>']
    if not STATE.get('config_path'):
        return ''.join(out) + f'<p class="w">{e(W["r_nocfg"])}</p>'
    lines, LAST_R['lines'] = LAST_R['lines'], []
    if lines:
        out.append('<div class="d">' + ''.join(f'<div class="w">{e(t)}</div>' for t in lines) + '</div>')
    data = status()
    now = sum(s.get('playing', 0) + s.get('waiting', 0) for s in data['instances'])
    out.append(f'<p>{e(W["r_intro"].format(s=10 + 5 * len(ORDER)))}</p>'
               f'<div class="d"><table><tr><th>{e(W["no"].format(k=""))}<th>{e(W["s_cond"])}<th>{e(W["s_now"])}'
               f'<th class="n">{e(W["s_seats"])}<th class="n">{e(W["started"])}<th class="n">{e(W["r_now"])}</tr>')
    for s in data['instances']:
        k = s['k']
        here = s.get('playing', 0) + s.get('waiting', 0)
        out.append(f'<tr><td>{k}<td>{e(INST[k]["session_config"])}<td>{e(INST[k].get("session_code", ""))}'
                   f'<td class="n">{s.get("slots", "-")}<td class="n">{s.get("started", "-")}'
                   f'<td class="n{" w" if here else ""}">{here}</tr>')
    out.append('</table></div>')
    if STATE.get('reset_id'):
        out.append(f'<p><small>{e(W["r_last"].format(t=STATE["reset_id"][:15].replace("_", " ")))}</small></p>')
    out.append(f'<form method="post" action="/desk/reset"><input type="hidden" name="t" value="{token()}">'
               f'<p>{e(W["r_type"].format(w=W["r_word"]))} <input name="word" autocomplete="off" size="12"></p>'
               + (f'<p><label><input type="checkbox" name="force" value="1"> {e(W["r_force"])}</label></p>' if now else '')
               + f'<p><button type="submit" style="padding:6px 16px;font-weight:600">{e(W["r_go"])}</button></p></form>')
    return ''.join(out)


def start_reset(form):
    """Check, then start "fanout.py reset" in its own process (it stops this desk too). Returns (reset id, errors)."""
    import subprocess
    if (form.get('word') or [''])[0].strip() != W['r_word']:
        return None, [W['r_bad'].format(w=W['r_word'])]
    cfg_path = STATE.get('config_path')
    if not cfg_path:
        return None, [W['r_nocfg']]
    CACHE['t'] = 0
    now = sum(s.get('playing', 0) + s.get('waiting', 0) for s in status()['instances'])
    if now and not form.get('force'):
        return None, [W['r_busy'].format(a=now)]
    import fanout
    try:   # what "reset" reads first: stop nothing if the config or its environment variables are not right
        fanout.load(cfg_path)
    except SystemExit as err:
        return None, [W['r_cfg'].format(m=str(err.code)[:300])]
    except Exception as err:
        return None, [W['r_cfg'].format(m=type(err).__name__)]
    if not RESETTING.acquire(blocking=False):
        return None, [W['r_running']]
    rid = time.strftime('%Y%m%d_%H%M%S_') + secrets.token_hex(3)
    log = open(reset_log(), 'a')
    log.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} reset {rid} from the overview\n")
    log.flush()
    subprocess.Popen([sys.executable, str(Path(fanout.__file__).resolve()), 'reset', cfg_path, rid],
                     stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    return rid, []


def page_wait(rid):
    e = html.escape
    return (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(W["reset"])}</title><style>{CSS}</style><h1>{e(W["reset"])}</h1>'
            f'<p id="m">{e(W["r_wait"])}</p><p id="s" class="w" style="display:none">{e(W["r_slow"].format(f=reset_log()))}</p>'
            '<script>const id=' + json.dumps(rid) + ', t0=Date.now();'
            'async function poll(){try{const r=await fetch("/status.json",{cache:"no-store"});'
            'if(r.ok){const d=await r.json();if(d.reset===id){location.href="/desk";return}}}catch(e){}'
            'if(Date.now()-t0>240000)document.getElementById("s").style.display="";setTimeout(poll,2000)}'
            'setTimeout(poll,3000)</script>')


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
        if (PUBLIC or u.path in ('/desk/export.zip', '/desk/sessions', '/desk/reset') or u.path.startswith('/desk/links')) \
                and not self.authed():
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
            return self.send(200, json.dumps({**status(), 'load': load_json()}, ensure_ascii=False), 'application/json')
        if u.path in ('/', '/desk'):
            return self.send(200, page(status()))
        if u.path == '/desk/sessions':
            return self.send(200, page_sessions())
        if u.path == '/desk/links':
            return self.send(200, page_links())
        if u.path == '/desk/reset':
            return self.send(200, page_reset())
        m = re.fullmatch(r'/desk/links/(links_\d{8}_\d{6}(?:_\d+)?\.csv)', u.path)
        if m and (LINKS_DIR / m.group(1)).is_file():
            return self.send(200, (LINKS_DIR / m.group(1)).read_bytes(), 'text/csv; charset=utf-8', filename=m.group(1))
        m = re.fullmatch(r'/desk/inst/(\d+)', u.path)
        if m and int(m.group(1)) in INST:
            return self.send(200, page_one(int(m.group(1)), (urllib.parse.parse_qs(u.query).get('sort') or [''])[0]))
        m = re.fullmatch(r'/desk/open/(\d+)', u.path)
        if m and int(m.group(1)) in INST:  # go to that oTree server's admin pages (switch the cookie, then redirect)
            k = int(m.group(1))
            return self.send(302, '', location=f"{PUBLIC or INST[k]['url']}/SessionMonitor/{INST[k].get('session_code', '')}",
                             cookies=[f'fanout_inst={k}; Path=/; Max-Age=86400; SameSite=Lax; HttpOnly{SECURE}'])
        self.send(404, 'not found')

    def do_POST(self):
        """Only the forms of the sessions and links pages (password, the form's own token, and a request from this site)."""
        u = urllib.parse.urlparse(self.path)
        if u.path not in ('/desk/sessions', '/desk/links', '/desk/reset'):
            return self.send(404, 'not found')
        if not self.authed():
            return self.send(401, 'password required', auth=True)
        origin = self.headers.get('Origin')
        if origin and origin != 'null' and urllib.parse.urlparse(origin).netloc != self.headers.get('Host'):
            return self.send(403, 'forbidden')
        size = int(self.headers.get('Content-Length') or 0)
        if size > 100_000:
            return self.send(413, 'too large')
        form = urllib.parse.parse_qs(self.rfile.read(size).decode('utf-8', 'replace'))
        if not hmac.compare_digest((form.get('t') or [''])[0], token()):
            return self.send(403, 'forbidden')
        if u.path == '/desk/reset':
            rid, errors = start_reset(form)
            if rid is None:
                LAST_R['lines'] = errors
                return self.send(303, '', location='/desk/reset')
            return self.send(200, page_wait(rid))
        if u.path == '/desk/links':
            if not BY_LABEL:
                return self.send(303, '', location='/desk/links')
            name, result = make_links(form)
            if name is None:
                LAST_L['lines'] = result
                return self.send(303, '', location='/desk/links')
            return self.send(200, '﻿' + result, 'text/csv; charset=utf-8', filename=name)
        LAST['lines'] = create_sessions(form)
        self.send(303, '', location='/desk/sessions')

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 512   # the default of 5 overflows when many people arrive at once


if __name__ == '__main__':
    if os.path.exists('/proc/stat'):
        threading.Thread(target=load_loop, daemon=True).start()
    Server((sys.argv[2], int(sys.argv[3])), H).serve_forever()
