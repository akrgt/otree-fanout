"""otree-fanout: run N independent oTree servers side by side as one study.

oTree itself is not modified. Each oTree server (its own process and its own database) runs one
session, and a small front desk sends each participant to one of them.

  python fanout.py up     fanout.toml   # start N oTree servers and the front desk
  python fanout.py status fanout.toml   # head counts
  python fanout.py export fanout.toml   # merge every server's export into one CSV
  python fanout.py down   fanout.toml   # stop everything
  python fanout.py revive fanout.toml   # restart any oTree server that has died, keeping its data (PostgreSQL only)
  python fanout.py watch  fanout.toml   # keep checking, and revive automatically (runs until stopped)
  python fanout.py backup fanout.toml   # copy every server's database once, straight from the database
  python fanout.py desk   fanout.toml   # restart the front desk only (takes [dashboard] and [messages] again)
  python fanout.py unit   fanout.toml   # write a systemd unit that runs "watch" on this config (for reboots)
  python fanout.py reset  fanout.toml   # empty every database and start again with the same links and password

"up" refuses when a database already has participants ("revive" goes on with them);
"up fanout.toml --fresh" starts over anyway, after copying those databases.

Keep run_dir outside synced folders (Dropbox etc.).
"""
import csv
import io
import base64
import html
import json
import pickle
import os
import re
import resource
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKIP = shutil.ignore_patterns('db.sqlite3', '__pycache__', '_trash*', '*.pyc', '.git', '.DS_Store', '._*')
# Text shown to participants by the front desk. Override any of them in the [messages] table of the config.
MESSAGES = dict(
    full='This study has reached its number of participants.',
    invalid='This link cannot be used. Please open the link you were given, exactly as it is.',
    reopen='Please open the link you were given again. You will continue from where you left off.',
    down='The server is restarting. Please keep this page open; it will continue by itself in a few seconds.',
)
# While a server is down, the entrance holds each request this long and keeps trying to connect, so a
# restart of a few seconds looks like a slow page. Requests that still fail get the "down" page.
HOLD = '''            lb_try_duration 10s
            lb_try_interval 250ms
'''


def load(path):
    cfg = tomllib.loads(Path(path).read_text(encoding='utf-8'))
    cfg['config_path'] = Path(path).resolve()
    cfg['run_dir'] = Path(os.path.expanduser(cfg['run_dir']))
    cfg['project'] = (Path(path).resolve().parent / os.path.expanduser(cfg['project'])).resolve()
    cfg.setdefault('host', '127.0.0.1')
    cfg.setdefault('desk_port', 8100)
    cfg.setdefault('base_port', 8101)
    cfg.setdefault('room', 'main')
    cfg.setdefault('otree', 'otree')
    cfg['messages'] = {**MESSAGES, **cfg.get('messages', {})}
    if cfg.get('labels'):
        cfg.setdefault('labels_per_instance', 1000)
        if '{k}' not in cfg['labels'] or '{n' not in cfg['labels']:
            sys.exit('labels must contain {k} (the oTree number) and {n} (a running number; {n:04d} sets the width)')
    cfg['otree'] = os.path.expanduser(cfg['otree'])
    if cfg.get('admin_password'):
        cfg['admin_password'] = os.path.expandvars(cfg['admin_password'])
        if '${' in cfg['admin_password'] or len(cfg['admin_password']) < 8:
            sys.exit('admin_password: the environment variable is not set, or the password is shorter than 8 characters')
    for spec in cfg.get('instance', []):
        spec['cpu'] = cores(spec.get('cpu'))
    if cfg.get('database_url'):  # environment variables such as ${FANOUT_DB_PASSWORD} keep the password out of the file
        cfg['database_url'] = os.path.expandvars(cfg['database_url'])
        if '${' in cfg['database_url']:
            sys.exit('database_url refers to an environment variable that is not set')
    return cfg


def cores(value):
    """[[instance]] cpu = 3 or cpu = [2, 3]: the CPU cores this oTree server may run on (Linux only).
    Returns a sorted list, or [] when not set."""
    if value is None or value == []:
        return []
    got = sorted({value} if isinstance(value, int) else set(value))
    if not hasattr(os, 'sched_setaffinity'):
        sys.exit('cpu (choosing the cores of an oTree server) works on Linux only')
    usable = os.sched_getaffinity(0)
    bad = [c for c in got if not isinstance(c, int) or c not in usable]
    if bad:
        sys.exit(f'cpu: core {bad[0]} does not exist on this machine (cores here: {min(usable)} to {max(usable)})')
    return got


def pinned(cpus):
    """preexec_fn for Popen: the new process (and what it starts, e.g. the timeout worker) runs on these cores."""
    return (lambda: os.sched_setaffinity(0, cpus)) if cpus else None


def state_path(cfg):
    return cfg['run_dir'] / 'state.json'


def read_state(cfg):
    return json.loads(state_path(cfg).read_text())


def update_state(path, change):
    """Read state.json, apply change(state) and write it back, under a lock. The front desk (new sessions) and
    the watcher (revived servers) both write it; each changes only its own fields, so neither undoes the other."""
    import fcntl
    path = Path(path)
    with open(path.with_name(path.name + '.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = json.loads(path.read_text())
        change(st)
        tmp = path.with_name(path.name + '.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(json.dumps(st, indent=1))
        tmp.replace(path)
        return st


def new_session(path, k, n):
    """Create a new session of oTree server k's own config in its room, for n participants, and record it in
    state.json (the overview and the export follow it). oTree makes the room lead to the new session; the old
    session and its data stay in the database. Returns the new session code."""
    st = json.loads(Path(path).read_text())
    i = next(j for j in st['instances'] if j['k'] == k)
    r = json.loads(http(i['url'] + '/api/sessions', st['rest_key'], dict(
        session_config_name=i['session_config'], num_participants=n, room_name=i['room'])))

    def record(s):
        for j in s['instances']:
            if j['k'] == k:
                j.setdefault('sessions', [j['session_code']] if j.get('session_code') else []).append(r['code'])
                j.update(session_code=r['code'], n=n)
    update_state(path, record)
    return r['code']


def http(url, key=None, data=None, timeout=120):
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['otree-rest-key'] = key
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method='POST' if body else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check_db_target(cfg, d, env, k):
    """Before resetdb, confirm that the database the copied settings.py ends up with is the intended one."""
    py = Path(shutil.which(cfg['otree']) or cfg['otree']).resolve().parent / 'python'
    code = "import sys; sys.argv=['otree','prodserver']; import settings, os; print(os.environ.get('DATABASE_URL',''))"
    got = subprocess.run([str(py), '-c', code], cwd=d, env=env, capture_output=True, text=True)
    want = env.get('FANOUT_DATABASE_URL', '')
    if got.returncode != 0 or (got.stdout.strip().splitlines() or [''])[-1] != want:
        sys.exit(f'oTree {k}: after loading settings.py the database is not the configured one; resetdb was not run\n'
                 f'{got.stderr[-500:]}')


def add_report_tab(cfg, d, env, name):
    """Add a "Report" tab to this server's admin pages that shows the overview of all servers (/desk).
    oTree shows the tab when an app has admin_report.html; the file goes into the copy only, into the first
    app of the session config, and only if that app has no report of its own."""
    py = Path(shutil.which(cfg['otree']) or cfg['otree']).resolve().parent / 'python'
    code = ("import sys; name = sys.argv[1]; sys.argv = ['otree', 'prodserver']; import settings; "
            "print([c for c in settings.SESSION_CONFIGS if c['name'] == name][0]['app_sequence'][0])")
    got = subprocess.run([str(py), '-c', code, name], cwd=d, env=env, capture_output=True, text=True)
    app = (got.stdout.strip().splitlines() or [''])[-1]
    if got.returncode != 0 or not (d / app).is_dir() or not app:
        return False
    if (d / app / 'admin_report.html').exists() or (d / app / 'AdminReport.html').exists():
        return False
    src = '/desk' if cfg.get('public_url') else f"http://{cfg['host']}:{cfg['desk_port']}/desk"
    link = ('すべての条件の状況を別のページで開く' if cfg.get('dashboard', {}).get('language') == 'ja'
            else 'Open the overview of all servers in its own page')
    (d / app / 'admin_report.html').write_text(
        f'<p><a href="{src}" target="_top">{link}</a></p>\n'
        f'<iframe src="{src}" style="width:100%;height:80vh;border:1px solid #ddd;border-radius:8px"></iframe>\n',
        encoding='utf-8')
    return True


def down_page(cfg):
    """Caddy directives for the page shown when a server does not answer. The page opens the same address
    again after 5 seconds with a GET, so a form that was being sent is never sent twice."""
    msg = html.escape(cfg['messages']['down']).replace('{', '&#123;').replace('}', '&#125;')
    return '\n'.join([
        '    handle_errors {',
        '        @down expression `{err.status_code} in [502, 503, 504]`',
        '        handle @down {',
        '            header Content-Type "text/html; charset=utf-8"',
        '            header Cache-Control no-store',
        '            respond <<HTML',
        '<!doctype html><html><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta http-equiv="refresh" content="5;url={http.request.orig_uri}"></head>',
        f'<body style="font-family:sans-serif;margin:3em auto;max-width:32em;padding:0 1em;font-size:1.2em"><p>{msg}</p></body></html>',
        'HTML {err.status_code}',
        '        }',
        '    }'])


def caddyfile(cfg, instances):
    """Config for the public entrance (Caddy). It reads the cookie fanout_inst=k set by the front desk
    and passes the request to that oTree server."""
    url = cfg['public_url'].rstrip('/')
    # An http:// address is served on plain HTTP without a certificate
    domain = url if url.startswith('http://') else url.split('://', 1)[-1]
    desk = f"{cfg['host']}:{cfg['desk_port']}"
    head = []
    if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', domain):
        # https://<IP address>: get a certificate without a domain name (Let's Encrypt short-lived
        # certificates, Caddy 2.10+). Browsers send no SNI when connecting by IP, so make this
        # certificate the one used when no name is given.
        head = ['{', f'    default_sni {domain}', '    cert_issuer acme {', '        profile shortlived', '    }', '}', '']
    lang = []
    if cfg.get('content_language'):
        # oTree's participant pages say no language (<html> without lang), so browsers may draw kanji with
        # Chinese glyphs. The Content-Language header is the fallback language of a page (HTML standard);
        # "?" sets it only when the response has none.
        if not re.fullmatch(r'[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*', cfg['content_language']):
            sys.exit('content_language must be a language tag such as "ja"')
        lang = [f"    header ?Content-Language {cfg['content_language']}"]
    out = head + [f'{domain} {{', '    encode gzip'] + lang + ['    @desk path /join /desk /desk/* /status.json',
           f'    handle @desk {{\n        reverse_proxy {desk} {{\n{HOLD}        }}\n    }}',
           # A room URL (/room/...) goes to the front desk first, which picks the oTree server. Only the
           # request the desk redirects to (it carries welcome_page_ok=1) is passed on to oTree.
           '    @entry {\n        path /room/*\n        not query welcome_page_ok=1\n    }',
           f'    handle @entry {{\n        reverse_proxy {desk} {{\n{HOLD}        }}\n    }}']
    for i in instances:
        k = i['k']
        out += [f'    @i{k} header_regexp i{k} Cookie (^|;\\s*)fanout_inst={k}(;|$)',
                # keepalive off: oTree (uvicorn) closes idle connections after 5 seconds. If Caddy reuses one
                # at that moment for a POST, the participant gets a 502 and is stuck (observed under load).
                f"    handle @i{k} {{\n        reverse_proxy {cfg['host']}:{i['port']} {{\n{HOLD}            transport http {{\n"
                f"                keepalive off\n            }}\n        }}\n    }}"]
    out += [f'    handle {{\n        reverse_proxy {desk} {{\n{HOLD}        }}\n    }}', down_page(cfg), '}', '']
    return '\n'.join(out)


def started_in_db(db_url):
    """How many participants have opened their first page in this database (0 if oTree has never used it)."""
    import sqlalchemy
    eng = sqlalchemy.create_engine(db_url)
    try:
        with eng.connect() as con:  # dialect.has_table: in the SQLAlchemy of oTree 6 and in newer ones
            if not eng.dialect.has_table(con, 'otree_participant'):
                return 0
            return con.execute(sqlalchemy.text('select count(*) from otree_participant where visited')).scalar()
    finally:
        eng.dispose()


def up(cfg, fresh=False, keep=None, reset_id=None):
    """keep: the state of the run being replaced ("reset"): its admin password and REST key are used again,
    so the browser stays logged in and scripts keep working. Returns the folder the old run was moved to."""
    run = cfg['run_dir']
    old = None
    if state_path(cfg).exists() and any(group_members(i['pgid']) for i in read_state(cfg)['instances']):
        sys.exit('Already running. Run "down" first.')
    # "up" empties each database (resetdb). A folder can be moved aside, a database cannot, so refuse when
    # a database already has participants, unless --fresh is given; then copy it first.
    used = {}
    for k in range(1, len(cfg['instance']) + 1) if cfg.get('database_url') else []:
        n = started_in_db(cfg['database_url'].format(k=k))
        if n:
            used[k] = n
    if used and not fresh:
        sys.exit('The databases already hold participants: '
                 + ', '.join(f'oTree {k}: {n}' for k, n in used.items()) + '.\n'
                 '"up" would erase them. To go on with the same data, run "revive".\n'
                 'To start over anyway, add --fresh (each of these databases is copied first, '
                 'into <run_dir>/backup/before_up_<time>/).')
    if run.exists():  # never delete the previous run; move it aside
        old = run.with_name(run.name + time.strftime('_old_%Y%m%d_%H%M%S'))
        run.rename(old)
        print(f'Previous run folder moved to: {old}')
    run.mkdir(parents=True)
    if used:
        out = run / 'backup' / time.strftime('before_up_%Y%m%d_%H%M%S')
        out.mkdir(parents=True)
        out.parent.chmod(0o700)
        for k in used:
            pg_dump_to(cfg, cfg['database_url'].format(k=k), out / f'inst{k}.pgc')
        print(f'Copied the databases that had participants (oTree {", ".join(map(str, used))}) to: {out}')
    other = units_watching_other(cfg)
    if other:
        print('Note: the systemd unit ' + ', '.join(f'{u} watches {c}' for u, c in other)
              + f'.\n  If this study should come back by itself after a reboot, run: '
              f'python fanout.py unit {cfg["config_path"]}')
    # A new admin password for every run, unless the config fixes one (admin_password = "${FANOUT_ADMIN_PASSWORD}")
    key, pw = secrets.token_urlsafe(24), cfg.get('admin_password') or secrets.token_urlsafe(12)
    if keep:
        key, pw = keep['rest_key'], keep['admin_password']
    instances = []
    for k, spec in enumerate(cfg['instance'], start=1):
        d = run / f'inst{k}'
        shutil.copytree(cfg['project'], d, ignore=SKIP)
        for t in d.rglob('*.html'):
            # A template that has blank lines before {% extends %} makes oTree add a second extends,
            # and the page is rendered twice. Strip the leading whitespace in the copy.
            try:
                text = t.read_text(encoding='utf-8')
            except UnicodeDecodeError:  # not a text template (or not UTF-8): leave it alone
                continue
            if text != text.lstrip() and text.lstrip().startswith('{% extends'):
                t.write_text(text.lstrip(), encoding='utf-8')
                if k == 1:
                    print(f'Removed leading blank lines (in the copy only): {t.relative_to(d)}')
        port = cfg['base_port'] + k - 1
        env = dict(os.environ, PORT=str(port), OTREE_PRODUCTION='1', OTREE_AUTH_LEVEL='STUDY',
                   OTREE_ADMIN_PASSWORD=pw, OTREE_REST_KEY=key, OTREE_SECRET_KEY=secrets.token_urlsafe(24),
                   PYTHONUNBUFFERED='1')
        # prodserver starts its timeout worker by the name "otree". Put this otree first on PATH,
        # or an oTree from another environment may end up running as the worker.
        otree_bin = shutil.which(cfg['otree']) or cfg['otree']
        env['PATH'] = str(Path(otree_bin).resolve().parent) + os.pathsep + env.get('PATH', '')
        db_url = cfg.get('database_url')
        if db_url:
            env['DATABASE_URL'] = db_url.format(k=k)
        else:
            env.pop('DATABASE_URL', None)
        # Room: {k} in the name gives each oTree server its own room (room{k} -> room1, room2, ...).
        # With "labels", write this server's list of labels so that oTree also rejects labels not on it.
        room = cfg['room'].format(k=k)
        room_def = f'dict(name={room!r}, display_name={room!r})'
        label_file = None
        if cfg.get('labels'):
            (d / '_rooms').mkdir(exist_ok=True)
            label_file = d / '_rooms' / f'{room}.txt'
            label_file.write_text('\n'.join(cfg['labels'].format(k=k, n=n)
                                            for n in range(1, cfg['labels_per_instance'] + 1)) + '\n')
            room_def = (f'dict(name={room!r}, display_name={room!r}, '
                        f"participant_label_file={'_rooms/' + room + '.txt'!r})")
        # Lines appended to the copied settings.py (the original project is never changed).
        # If settings.py hard-codes DATABASE_URL, resetdb would wipe some other database, so set it back last.
        with open(d / 'settings.py', 'a', encoding='utf-8') as f:
            f.write('\n\n# ---- lines added by otree-fanout (not in the original) ----\n'
                    'import os as _fanout_os\n'
                    "if _fanout_os.environ.get('FANOUT_DATABASE_URL'):\n"
                    "    _fanout_os.environ['DATABASE_URL'] = _fanout_os.environ['FANOUT_DATABASE_URL']\n"
                    'else:\n'
                    "    _fanout_os.environ.pop('DATABASE_URL', None)\n"
                    f"ROOMS = [{room_def}]\n"
                    # Only this server's config can be chosen on its admin pages, so that a session created
                    # there again cannot be another condition by mistake ("all_session_configs = true" keeps all)
                    + ('' if cfg.get('all_session_configs') else
                       f"SESSION_CONFIGS = [_c for _c in SESSION_CONFIGS if _c['name'] == {spec['session_config']!r}]\n")
                    +
                    # A hard-coded DEBUG = True would show oTree's debug panel to participants
                    "DEBUG = _fanout_os.environ.get('OTREE_PRODUCTION') in [None, '', '0']\n")
        env['FANOUT_DATABASE_URL'] = env.get('DATABASE_URL', '')
        check_db_target(cfg, d, env, k)
        add_report_tab(cfg, d, env, spec['session_config'])
        subprocess.run([cfg['otree'], 'resetdb', '--noinput'], cwd=d, env=env, check=True,
                       stdout=subprocess.DEVNULL)
        log = open(d / 'server.log', 'w')
        raise_nofile()   # also when "up" or "reset" is run from a shell that has the default limit of 1,024
        p = subprocess.Popen([cfg['otree'], 'prodserver', f"{cfg['host']}:{port}"], cwd=d, env=env,
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                             preexec_fn=pinned(spec['cpu']))
        instances.append(dict(k=k, port=port, pgid=p.pid, dir=str(d), db_url=env.get('DATABASE_URL'), cpu=spec['cpu'],
                              session_config=spec['session_config'], n=spec['participants'],
                              url=f"http://{cfg['host']}:{port}", room=room,
                              label_file=str(label_file) if label_file else ''))
    state = dict(rest_key=key, admin_password=pw, room=cfg['room'], instances=instances,
                 route='label' if cfg.get('labels') else 'order', messages=cfg['messages'],
                 dashboard=cfg.get('dashboard', {}),
                 desk_url=f"http://{cfg['host']}:{cfg['desk_port']}", public_url=cfg.get('public_url', ''),
                 config_path=str(cfg['config_path']),   # the overview's "empty the databases" runs "reset" on it
                 starting=True)  # a watcher that is already running (systemd) keeps its hands off until "up" is done
    if reset_id:
        state['reset_id'] = reset_id
    if cfg.get('public_url'):
        (run / 'Caddyfile').write_text(caddyfile(cfg, instances), encoding='utf-8')
    state_path(cfg).write_text(json.dumps(state, indent=1))
    state_path(cfg).chmod(0o600)

    for i in instances:  # wait for each server, then create its session
        for _ in range(60):
            try:
                http(i['url'] + '/api/otree_version', key, timeout=3)
                break
            except (urllib.error.URLError, ConnectionError, OSError):
                time.sleep(0.5)
        else:
            sys.exit(f"oTree {i['k']} did not start. See {i['dir']}/server.log")
        r = json.loads(http(i['url'] + '/api/sessions', key, dict(
            session_config_name=i['session_config'], num_participants=i['n'], room_name=i['room'])))
        i['session_code'] = r['code']
        i['sessions'] = [r['code']]   # every session fanout has created on this server (the export keeps them all)
        print(f"oTree {i['k']}: {i['url']}  {i['session_config']}  {i['n']} participants  session {r['code']}"
              + (f"  cores {','.join(map(str, i['cpu']))}" if i.get('cpu') else ''))
    state_path(cfg).write_text(json.dumps(state, indent=1))

    log = open(run / 'desk.log', 'w')
    p = subprocess.Popen([sys.executable, str(HERE / 'desk.py'), str(state_path(cfg)), cfg['host'],
                          str(cfg['desk_port'])], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    state['desk_pgid'] = p.pid
    for _ in range(40):   # return only when the front desk answers
        if port_open(state['desk_url']):
            break
        time.sleep(0.25)
    state.pop('starting')
    state_path(cfg).write_text(json.dumps(state, indent=1))
    base = (cfg.get('public_url') or state['desk_url']).rstrip('/')
    if cfg.get('labels'):
        first = instances[0]
        print(f"\nEntrance:  personal links of the form {base}/room/{first['room']}"
              f"?participant_label={cfg['labels'].format(k=1, n=1)}"
              f"  ({cfg['labels_per_instance']} labels per oTree; the label decides the oTree)")
    else:
        print(f"\nEntrance:  {base}/join   (?participant_label=<label> may be added)")
    print(f"Overview:  {base}/desk")
    if cfg.get('public_url'):
        print(f"Caddy config: {run / 'Caddyfile'}")
    print(f"Admin password and REST key: {state_path(cfg)} (user admin / admin_password)")
    return old


def stop_servers(st):
    """Stop the oTree servers and the front desk of a run (not the watcher). Returns the number of processes."""
    # by process group AND command line: after a reboot the numbers in state.json may belong to other programs
    groups = [(i['pgid'], 'otree') for i in st['instances']] + ([(st['desk_pgid'], 'desk.py')] if st.get('desk_pgid') else [])
    stopped = set()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = [pid for g, word in groups for pid in group_members(g, word)]
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, sig)
                stopped.add(pid)
            except ProcessLookupError:
                pass
        time.sleep(2)
    return len(stopped)


def reset(cfg, reset_id=None):
    """Empty every database and start again: new sessions in the same rooms, so the same links work again from
    the start. The same as "down" and "up --fresh" (the old run folder is moved aside, and each database that has
    participants is copied first), except that the watcher keeps running, the admin password and the REST key stay
    the same. The links page starts again from the first label, as the same links are used again; its earlier
    lists are kept. The overview's button runs this."""
    old_state = read_state(cfg)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} reset: stopping the oTree servers and the front desk", flush=True)
    update_state(state_path(cfg), lambda s: s.update(starting=True))   # the watcher keeps its hands off
    try:
        print('Stopped:', stop_servers(old_state), 'processes', flush=True)
        old = up(cfg, fresh=True, keep=old_state, reset_id=reset_id)
    except BaseException:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} reset FAILED; nothing more was done. "
              f'Look at the lines above, then run "up --fresh" or "revive".', flush=True)
        raise
    # the links page starts again from the first label (the same links are used again); its earlier lists are kept
    for name in ('links', 'links.log', 'sessions.log'):
        if old and (old / name).exists():
            (shutil.copytree if (old / name).is_dir() else shutil.copy2)(old / name, cfg['run_dir'] / name)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} reset done; the old run is in {old}", flush=True)


def port_open(url, timeout=1.0):
    """True if something accepts connections at the host:port of url."""
    host, port = url.split('://', 1)[-1].split('/')[0].rsplit(':', 1)
    try:
        socket.create_connection((host, int(port)), timeout).close()
        return True
    except OSError:
        return False


def health(inst, key):
    """'ok', 'dead' (nothing listens on the port) or 'slow' (listening, but no answer in 10 seconds)."""
    if not port_open(inst['url']):
        return 'dead'
    try:
        http(inst['url'] + '/api/otree_version', key, timeout=10)
        return 'ok'
    except (urllib.error.URLError, ConnectionError, OSError):
        return 'slow' if port_open(inst['url']) else 'dead'


def group_members(pgid, word='otree'):
    """Pids in process group pgid whose command line contains word. After a reboot a pgid may belong to
    some other program, so nothing is killed on the pgid alone."""
    out = subprocess.run(['ps', '-eo', 'pid=,pgid=,stat=,args='], capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        # a zombie ("<defunct>") has already stopped; it only waits for its parent (e.g. the watcher) to collect it
        if len(parts) == 4 and parts[1] == str(pgid) and not parts[2].startswith('Z') and word in parts[3]:
            pids.append(int(parts[0]))
    return pids


def kill_group(pgid, word='otree'):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = group_members(pgid, word)
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        time.sleep(2)


def raise_nofile():
    """Every participant holds at least one connection; do not restart a server under the default limit of 1,024."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 65536 if hard == resource.RLIM_INFINITY else min(65536, hard)
    if soft != resource.RLIM_INFINITY and soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))


def revive_instance(cfg, st, i):
    """Start one oTree server again on the same database. Nothing is copied, appended or reset."""
    if not i.get('db_url'):
        sys.exit('revive needs PostgreSQL (database_url): with SQLite a killed oTree loses what it had not yet saved')
    kill_group(i['pgid'])  # what is left of the old one, e.g. its timeout worker (two workers would both submit timeouts)
    raise_nofile()
    env = dict(os.environ, PORT=str(i['port']), OTREE_PRODUCTION='1', OTREE_AUTH_LEVEL='STUDY',
               OTREE_ADMIN_PASSWORD=st['admin_password'], OTREE_REST_KEY=st['rest_key'], PYTHONUNBUFFERED='1',
               DATABASE_URL=i['db_url'], FANOUT_DATABASE_URL=i['db_url'])
    otree_bin = shutil.which(cfg['otree']) or cfg['otree']
    env['PATH'] = str(Path(otree_bin).resolve().parent) + os.pathsep + env.get('PATH', '')
    log = open(Path(i['dir']) / 'server.log', 'a')
    log.write(f"\n---- revived by otree-fanout at {time.strftime('%Y-%m-%d %H:%M:%S')} ----\n")
    log.flush()
    p = subprocess.Popen([cfg['otree'], 'prodserver', f"{cfg['host']}:{i['port']}"], cwd=i['dir'], env=env,
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                         preexec_fn=pinned(i.get('cpu')))  # the cores chosen at "up" (cpu in the config)
    i['pgid'] = p.pid
    update_state(state_path(cfg), lambda s: [j.update(pgid=p.pid) for j in s['instances'] if j['k'] == i['k']])
    for _ in range(120):
        try:
            http(i['url'] + '/api/otree_version', st['rest_key'], timeout=3)
            return True
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.5)
    return False


def revive_desk(cfg, st):
    if st.get('desk_pgid'):
        kill_group(st['desk_pgid'], 'desk.py')
    raise_nofile()
    log = open(cfg['run_dir'] / 'desk.log', 'a')
    p = subprocess.Popen([sys.executable, str(HERE / 'desk.py'), str(state_path(cfg)), cfg['host'],
                          str(cfg['desk_port'])], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    st['desk_pgid'] = p.pid
    update_state(state_path(cfg), lambda s: s.update(desk_pgid=p.pid))
    for _ in range(40):
        if port_open(st['desk_url']):
            return True
        time.sleep(0.25)
    return False


def restart_desk(cfg):
    """Restart the front desk only, so that it takes [dashboard] and [messages] from the config again.
    The oTree servers are not touched. People who arrive during the restart (well under a second) see the
    proxy's "down" page or an error and can open their link again."""
    st = read_state(cfg)
    if st.get('stopped'):
        sys.exit('This run was stopped by "down"; use "revive" (same data) or "up" (new, empty databases).')
    st = update_state(state_path(cfg), lambda s: s.update(dashboard=cfg.get('dashboard', {}), messages=cfg['messages'],
                                                          config_path=str(cfg['config_path']),
                                                          starting=True))  # the watcher keeps off
    try:
        ok = revive_desk(cfg, st)
    finally:
        update_state(state_path(cfg), lambda s: s.pop('starting', None))
    print('The front desk is running again with the settings of the config.' if ok else 'DID NOT START, see desk.log')


def revive(cfg):
    """Restart whatever is not answering. Servers that answer are left alone."""
    if read_state(cfg).get('stopped'):  # "down" had stopped this run; "revive" starts it again with the same data
        print('This run had been stopped by "down"; starting it again with the same data.')
    # While this command works, a running watcher must not start the same servers a second time.
    st = update_state(state_path(cfg), lambda s: (s.pop('stopped', None), s.update(starting=True)))
    n = 0
    try:
        for i in st['instances']:
            h = health(i, st['rest_key'])
            if h == 'ok':
                continue
            ok = revive_instance(cfg, st, i)
            n += 1
            print(f"oTree {i['k']} was {h}: {'running again' if ok else 'DID NOT START, see ' + i['dir'] + '/server.log'}")
        if not port_open(st['desk_url']):
            n += 1
            print('front desk was dead:', 'running again' if revive_desk(cfg, st) else 'DID NOT START, see desk.log')
    finally:
        update_state(state_path(cfg), lambda s: s.pop('starting', None))
    if not n:
        print('Everything answers; nothing was restarted.')


def pg_dump_to(cfg, db_url, path):
    """Copy one PostgreSQL database into a file (pg_dump's own format; pg_restore reads it)."""
    from sqlalchemy.engine.url import make_url  # this path exists in old and new SQLAlchemy
    u = make_url(db_url)
    env = dict(os.environ)  # the password goes through the environment, not the command line
    for name, v in (('PGHOST', u.query.get('host') or u.host), ('PGPORT', u.query.get('port') or u.port),
                    ('PGUSER', u.username), ('PGPASSWORD', u.password), ('PGDATABASE', u.database)):
        if v:
            env[name] = str(v)
    got = subprocess.run([os.path.expanduser(cfg.get('pg_dump', 'pg_dump')), '-Fc', '-f', str(path)],
                         env=env, capture_output=True, text=True, timeout=600)
    if got.returncode != 0:
        raise RuntimeError(f"pg_dump failed for {u.database}: {got.stderr.strip()[-300:]}")


UNIT_DIR = Path('/etc/systemd/system')
UNIT_NAME = 'fanout-watch'


def units_watching_other(cfg, where=UNIT_DIR):
    """[(unit, config)] for systemd units that run "fanout.py watch" on a config other than this one."""
    found = []
    try:
        files = sorted(where.glob('*.service'))
    except OSError:
        return found
    for f in files:
        try:
            text = f.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        m = re.search(r'fanout\.py\s+watch\s+(\S+?)[\'"]?(\s|$)', text)
        if not m:
            continue
        wd = re.search(r'^WorkingDirectory=(.+)$', text, re.M)
        conf = Path(os.path.expanduser(m.group(1).strip('\'"')))
        if not conf.is_absolute() and wd:
            conf = Path(wd.group(1).strip()) / conf
        if conf.resolve() != cfg['config_path']:
            found.append((f.stem, str(conf)))
    return found


def unit(cfg):
    """Write a systemd unit that runs "watch" on this config, so the study comes back by itself after a
    reboot. Writing into /etc needs sudo, so the file is written next to run_dir and the commands are shown."""
    otree_bin = Path(shutil.which(cfg['otree']) or cfg['otree'])
    env_file = Path(os.path.expanduser(cfg['env_file'])) if cfg.get('env_file') else otree_bin.parent.parent.parent / 'db.env'
    paths = [str(env_file), sys.executable, str(HERE / 'fanout.py'), str(cfg['config_path'])]
    if any("'" in p or '\n' in p for p in paths):
        sys.exit('A path contains a quote; write the unit by hand (see README)')
    run = f"exec {sys.executable} {HERE / 'fanout.py'} watch {cfg['config_path']}"
    if env_file.exists():
        start = f"/bin/bash -c 'set -a; . {env_file}; set +a; {run}'"
    else:
        start = f"/bin/bash -c '{run}'"
        print(f'No {env_file}: the unit sets no environment variables (set env_file = "..." in the config if needed)')
    text = '\n'.join([
        '[Unit]', 'Description=otree-fanout watcher (revives the oTree servers and the front desk)',
        f'# written by "fanout.py unit" for {cfg["config_path"]}',
        'After=network-online.target postgresql.service', 'Wants=postgresql.service', '',
        '[Service]', f'User={os.environ.get("USER") or os.getlogin()}', f'WorkingDirectory={HERE}',
        f'ExecStart={start}', 'LimitNOFILE=65536', 'Restart=always', 'RestartSec=5',
        '# stopping the watcher must not stop the oTree servers it started', 'KillMode=process', '',
        '[Install]', 'WantedBy=multi-user.target', ''])
    out = cfg['run_dir'].with_name(cfg['run_dir'].name + f'_{UNIT_NAME}.service')
    out.write_text(text, encoding='utf-8')
    print(f'Unit file for {cfg["config_path"].name}: {out}\nTo use it (replaces any unit of the same name):\n'
          f'  sudo cp {out} {UNIT_DIR / (UNIT_NAME + ".service")}\n'
          f'  sudo systemctl daemon-reload && sudo systemctl enable {UNIT_NAME} && sudo systemctl restart {UNIT_NAME}\n'
          f'Check: systemctl show -p ExecStart {UNIT_NAME}')
    other = [u for u in units_watching_other(cfg) if u[0] != UNIT_NAME]
    if other:
        print('Also running "watch" on another config: ' + ', '.join(f'{u} ({c})' for u, c in other))


def backup(cfg):
    """Copy every server's database into <run_dir>/backup/<time>/, straight from the database and not
    through oTree, so that no participant waits for it (pg_dump for PostgreSQL, SQLite's own backup call).
    The copies stay on this machine. Returns (folder, bytes, seconds)."""
    st = read_state(cfg)
    if shutil.disk_usage(cfg['run_dir']).free < 2 * 1024 ** 3:
        raise RuntimeError('less than 2 GB of disk left; no copy was made')
    out = cfg['run_dir'] / 'backup' / time.strftime('%Y%m%d_%H%M%S')
    tmp = out.with_name(out.name + '.partial')  # renamed when all copies are complete
    tmp.mkdir(parents=True)
    tmp.parent.chmod(0o700)
    t0 = time.time()
    for i in st['instances']:
        if i.get('db_url'):
            pg_dump_to(cfg, i['db_url'], tmp / f"inst{i['k']}.pgc")
        else:
            src = sqlite3.connect(f"file:{i['dir']}/db.sqlite3?mode=ro", uri=True, timeout=30)
            dst = sqlite3.connect(tmp / f"inst{i['k']}.sqlite3")
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
    tmp.rename(out)
    size = sum(f.stat().st_size for f in out.iterdir())
    return out, size, time.time() - t0


def backup_once(cfg):
    out, size, sec = backup(cfg)
    print(f'{out}  {size / 1e6:.1f} MB  {sec:.1f} s')


def watch(cfg, every=3, max_revives=5, window=600, retry_every=60):
    """Check every few seconds and revive what has died. A server that keeps dying (full disk, database
    down) is revived at once at most max_revives times per window seconds; after that it is reported and
    tried again only once every retry_every seconds, so that it comes back by itself when the cause is gone."""
    run = cfg['run_dir']
    pid_file = run / 'watch.pid'
    if pid_file.exists():
        old = pid_file.read_text().strip()
        if old.isdigit() and any('fanout.py' in line and ' watch' in line for line in subprocess.run(
                ['ps', '-p', old, '-o', 'args='], capture_output=True, text=True).stdout.splitlines()):
            sys.exit(f'A watcher is already running (pid {old}).')
    history, slow, held = {}, {}, {}

    def say(msg):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        try:
            with open(run / 'watch.log', 'a') as f:
                f.write(line + '\n')
        except OSError:  # no run folder yet
            pass

    def current():
        """(state, '') when there is something to watch, else (None, why not)."""
        try:
            st = read_state(cfg)
        except (OSError, ValueError):
            return None, 'there is no state.json ("up" has not run yet, or is running now)'
        if st.get('starting'):
            return None, '"up" or "revive" is starting the servers'
        if st.get('stopped'):
            return None, 'the run was stopped by "down"; waiting for "up" or "revive"'
        return st, ''
        if cfg.get('notify'):  # a command of your own; the message is passed as its last argument
            try:
                subprocess.Popen(shlex.split(os.path.expanduser(cfg['notify'])) + [msg],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as e:
                print('notify failed:', e, flush=True)

    def may_revive(key, name, where):
        """True if key may be revived now. Past the limit: one report, then one try every retry_every seconds."""
        history[key] = [t for t in history.get(key, []) if time.time() - t < window]
        if len(history[key]) < max_revives:
            held.pop(key, None)
            history[key].append(time.time())
            return True
        if key not in held:
            held[key] = time.time()
            say(f'{name} keeps dying; from now on it is tried once every {retry_every} s. Look at {where}')
            return False
        if time.time() - held[key] < retry_every:
            return False
        held[key] = time.time()
        return True

    def activity(st):
        """What changes whenever a participant does anything: per server, how many have started, the time of
        the last request and how far everyone is. Unchanged since the last copy = nothing new to copy."""
        out = []
        for i in st['instances']:
            ps = read_participants(i)
            out.append((sum(1 for p in ps if p['visited']), max((p['last'] or 0) for p in ps) if ps else 0,
                        sum((p['index'] or 0) for p in ps)))
        return out

    def backup_loop(every_s):
        """Copy the databases every every_s seconds, but only when a participant has done something since the
        last copy (an idle study does not pile up identical copies). One line per copy in backup.log; a
        failure is reported once."""
        failing, copied, idle = False, None, False
        while True:
            time.sleep(every_s)
            st = current()[0]
            if st is None:
                continue
            try:
                now = activity(st)
                if now == copied:
                    if not idle:
                        with open(run / 'backup.log', 'a') as f:
                            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} no participant has done anything since the "
                                    f"last copy; the next copy is made when one does\n")
                    idle = True
                    continue
                out, size, sec = backup(cfg)
                copied, idle = now, False
                with open(run / 'backup.log', 'a') as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {out.name} {size / 1e6:.1f} MB {sec:.1f} s\n")
                if failing:
                    say('backup works again')
                failing = False
            except Exception as e:  # the watcher must go on whatever happens to a copy
                if not failing:
                    say(f'backup FAILED: {e}')
                failing = True

    every_s = cfg.get('backup', {}).get('every', 0)
    if every_s:
        threading.Thread(target=backup_loop, args=(max(30, every_s),), daemon=True).start()
    say('the watcher has started' + (f'; copying the databases every {max(30, every_s)} s' if every_s else ''))
    idle, tick, rooms = None, 0, {}
    mine = set()   # servers this watcher started again; it collects them when they stop (else they stay as zombies)

    def collect():
        for pid in list(mine):
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    mine.discard(pid)
            except ChildProcessError:
                mine.discard(pid)

    try:
        while True:
            collect()
            if run.exists() and not pid_file.exists():  # also after "up" has moved the old run folder aside
                pid_file.write_text(str(os.getpid()))
            st, why = current()
            if st is None:
                if why != idle:
                    say(f'not watching: {why}')
                idle = why
                time.sleep(every)
                continue
            if idle != '':
                say(f'watching {len(st["instances"])} oTree servers and the front desk')
                history.clear(), slow.clear(), held.clear()
                idle = ''
            for i in st['instances']:
                k = i['k']
                h = health(i, st['rest_key'])
                slow[k] = slow.get(k, 0) + 1 if h == 'slow' else 0
                if h == 'ok' or (h == 'slow' and slow[k] < 3):
                    continue
                if not may_revive(k, f'oTree {k} ({i["session_config"]})', f'{i["dir"]}/server.log'):
                    continue
                t0 = time.time()
                ok = revive_instance(cfg, st, i)
                mine.add(i['pgid'])
                slow[k] = 0
                say(f'oTree {k} ({i["session_config"]}) was {h}; '
                    + (f'running again after {time.time() - t0:.1f} s' if ok else 'revive FAILED'))
            if not port_open(st['desk_url']) and may_revive('desk', 'front desk', 'desk.log'):
                ok = revive_desk(cfg, st)
                mine.add(st['desk_pgid'])
                say('front desk was dead; ' + ('running again' if ok else 'revive FAILED'))
            tick += 1
            if tick % 10 == 1:   # about every 30 s: note when a room is moved to a session fanout did not create
                for i in st['instances']:
                    try:
                        now_in = room_session(i)
                    except Exception:
                        continue
                    if now_in != i.get('session_code'):
                        # the front desk may be creating a session right now (it moves the room first and records
                        # the session a moment later): read the record again before calling it someone else's
                        time.sleep(2)
                        try:
                            i = next(j for j in read_state(cfg)['instances'] if j['k'] == i['k'])
                        except (OSError, ValueError, StopIteration):
                            continue
                    if now_in != rooms.get(i['k'], i.get('session_code')) and now_in != i.get('session_code'):
                        say(f"oTree {i['k']} ({i['session_config']}): the room now leads to session {now_in}, not to "
                            f"{i.get('session_code')} (created again or deleted on the admin pages?)")
                    rooms[i['k']] = now_in
            time.sleep(every)
    finally:
        if pid_file.exists() and pid_file.read_text().strip() == str(os.getpid()):
            pid_file.unlink()


def down(cfg):
    st = read_state(cfg)
    # A watcher that is restarted automatically (systemd, Restart=always) would bring everything back
    # a few seconds later. This mark tells it to wait for "up" or "revive".
    st['stopped'] = True
    state_path(cfg).write_text(json.dumps(st, indent=1))
    pid_file = cfg['run_dir'] / 'watch.pid'
    if pid_file.exists():  # stop the watcher first, or it would bring everything back
        w = pid_file.read_text().strip()
        if w.isdigit() and any('fanout.py' in line for line in subprocess.run(
                ['ps', '-p', w, '-o', 'args='], capture_output=True, text=True).stdout.splitlines()):
            os.kill(int(w), signal.SIGTERM)
            time.sleep(1)
            print('Stopped the watcher')
            # the watcher may have written its own copy of the state while it was being stopped
            st = dict(read_state(cfg), stopped=True)
            state_path(cfg).write_text(json.dumps(st, indent=1))
    print('Stopped:', stop_servers(st), 'processes')


PARTICIPANT_SQL = ('select label, code, visited, _index_in_pages, _max_page_index, _current_app_name, '
                   '_current_page_name, _round_number, is_on_wait_page, _last_request_timestamp, _vars, '
                   'id, _last_page_timestamp, _gbat_page_index, _gbat_grouped from otree_participant')
PARTICIPANT_COLS = ['label', 'code', 'visited', 'index', 'max_index', 'app', 'page', 'round', 'waiting', 'last', 'vars',
                    'id', 'page_since', 'gbat_index', 'gbat_grouped']


class Reader:
    """One read-only connection to one oTree server's database (does not go through oTree's global lock)."""

    def __init__(self, inst):
        if inst.get('db_url'):
            import sqlalchemy
            self.eng = sqlalchemy.create_engine(inst['db_url'])
            self.con = self.eng.connect()
            self.text = sqlalchemy.text
        else:
            self.eng = None
            self.con = sqlite3.connect(f"file:{inst['dir']}/db.sqlite3?mode=ro", uri=True, timeout=2)

    def rows(self, sql):
        return self.con.execute(self.text(sql) if self.eng else sql).fetchall()

    def close(self):
        self.con.close()
        if self.eng:
            self.eng.dispose()


def of_session(inst):
    """SQL condition: only the participants of the session that fanout started (or recorded) on this server.
    A session created again on oTree's admin pages leaves the old one in the database; its people are not counted."""
    code = inst.get('session_code') or ''
    if not re.fullmatch(r'[a-z0-9]{1,40}', code):
        return ''
    return f" where session_id in (select id from otree_session where code = '{code}')"


def room_session(inst, reader=None):
    """Code of the session that this server's room now leads to (None if the room has none).
    oTree keeps this in otree_roomtosession; creating a session in the room on the admin pages changes it."""
    r = reader or Reader(inst)
    try:
        got = r.rows("select s.code from otree_roomtosession t join otree_session s on t.session_id = s.id "
                     f"where t.room_name = '{inst.get('room', '')}'" if re.fullmatch(r'[\w-]{1,100}', inst.get('room', ''))
                     else "select s.code from otree_roomtosession t join otree_session s on t.session_id = s.id")
    finally:
        if not reader:
            r.close()
    return got[0][0] if got else None


def read_participants(inst, reader=None):
    """Read one oTree server's participant table directly and read-only (the recorded session only)."""
    r = reader or Reader(inst)
    try:
        rows = r.rows(PARTICIPANT_SQL + of_session(inst))
    finally:
        if not reader:
            r.close()
    return [dict(zip(PARTICIPANT_COLS, row)) for row in rows]


def participant_vars(raw):
    """participant.vars as oTree stores it (a pickle written by oTree itself, base64 text)."""
    try:
        return pickle.loads(base64.b64decode(raw)) if raw else {}
    except Exception:
        return {}


def state_of(p, now, stale_after=90):
    """Where a participant who has started is: 'finished', 'stale' (no request for stale_after seconds),
    'waiting' (on a wait page) or 'playing'. The overview and the per-participant page both use this."""
    if p['index'] >= p['max_index']:
        return 'finished'
    if p['last'] and now - p['last'] > stale_after:
        return 'stale'
    return 'waiting' if p['waiting'] else 'playing'


def marked(v, rule):
    """[dashboard.count] rule 'key' (true when participant.vars[key] is true) or 'key=value'."""
    key, eq, want = rule.partition('=')
    return (str(v.get(key)) == want) if eq else bool(v.get(key))


def summarize(inst, stale_after=90, count=None, participants=None):
    """Head counts for one oTree server. count = {title: 'key' or 'key=value'} also counts the participants
    whose participant.vars[key] is true (or equals value); see [dashboard.count] in the config."""
    now = time.time()
    ps = read_participants(inst) if participants is None else participants
    s = dict(k=inst['k'], session_config=inst['session_config'], slots=len(ps), started=0, finished=0,
             waiting=0, playing=0, stale=0, pages={}, rounds={}, counts={c: 0 for c in count or {}})
    for p in ps:
        if not p['visited']:
            continue
        s['started'] += 1
        if count:
            v = participant_vars(p['vars'])
            for title, rule in count.items():
                if marked(v, rule):
                    s['counts'][title] += 1
        state = state_of(p, now, stale_after)
        s[state] += 1
        if state == 'finished':
            continue
        name = f"{p['app']}/{p['page']}"
        s['pages'][name] = s['pages'].get(name, 0) + 1
        if p['round'] is None:   # no round number yet (e.g. just arrived in a new app); count the page only
            continue
        r = s['rounds'].setdefault(name, [p['round'], p['round']])
        r[0], r[1] = min(r[0], p['round']), max(r[1], p['round'])
    return s


def read_groups(reader, participants):
    """{participant id: (group number, id in group)} for the app and round each participant is in now,
    read from oTree's own tables <app>_player and <app>_group. A participant who is still waiting to be
    grouped by arrival time has no entry, and neither has anyone in an app whose round has a single group
    for everyone (an app without groups). Returns {} if the tables cannot be read."""
    want = {}
    for p in participants:
        if p['visited'] and p['app'] and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', p['app']) and p['round']:
            if p['gbat_index'] == p['index'] and not p['gbat_grouped']:
                continue   # on a group_by_arrival_time wait page and not grouped yet: the stored group is a placeholder
            want.setdefault(p['app'], {}).setdefault(int(p['round']), set()).add(p['id'])
    out = {}
    for app, rounds in want.items():
        try:
            rows = reader.rows(f'select p.participant_id, p.round_number, g.id_in_subsession, p.id_in_group '
                               f'from "{app}_player" p join "{app}_group" g on g.id = p.group_id '   # quoted: app names may have capitals
                               f'where p.round_number in ({",".join(str(r) for r in sorted(rounds))})')
        except Exception:
            continue
        several = {}   # round -> group numbers; a round with one group for everyone is an app without groups
        for pid, rnd, group, member in rows:
            several.setdefault(rnd, set()).add(group)
        for pid, rnd, group, member in rows:
            if pid in rounds.get(rnd, ()) and len(several[rnd]) > 1:
                out[pid] = (group, member)
    return out


def detail(inst, stale_after=90, count=None, columns=None):
    """One row per participant who has started, for the per-participant page of the front desk.
    count: the marks of [dashboard.count]; columns = {title: participant.vars key} adds columns ([dashboard.columns]).
    Returns dict(summary=..., rows=[...]); the summary is made from the same read, so the numbers agree."""
    now = time.time()
    reader = Reader(inst)
    try:
        ps = read_participants(inst, reader)
        groups = read_groups(reader, ps)
    finally:
        reader.close()
    rows = []
    for p in ps:
        if not p['visited']:
            continue
        v = participant_vars(p['vars']) if (count or columns) else {}
        g = groups.get(p['id'])
        rows.append(dict(label=p['label'] or '', code=p['code'], state=state_of(p, now, stale_after), app=p['app'] or '',
                         page=p['page'] or '', round=p['round'], index=p['index'], max_index=p['max_index'],
                         group=g[0] if g else None, member=g[1] if g else None,
                         idle=int(now - p['last']) if p['last'] else None,
                         on_page=int(now - p['page_since']) if p['page_since'] else None,
                         marks=[title for title, rule in (count or {}).items() if marked(v, rule)],
                         extra={title: v.get(key) for title, key in (columns or {}).items()}))
    return dict(summary=summarize(inst, stale_after, count, ps), rows=rows, grouped=bool(groups), t=now)


def status(cfg):
    st = read_state(cfg)
    print(f"{'oTree':>5} {'config':<24} {'slots':>5} {'started':>7} {'active':>6} {'waiting':>7} {'idle':>5} "
          f"{'finished':>8}  up")
    for i in st['instances']:
        s = summarize(i)
        print(f"{s['k']:>5} {s['session_config']:<24} {s['slots']:>5} {s['started']:>7} {s['playing']:>6} "
              f"{s['waiting']:>7} {s['stale']:>5} {s['finished']:>8}  {'yes' if port_open(i['url']) else 'NO'}")


def collect_export(st):
    """The wide data of every oTree server, fetched one server after another.
    Returns ({file name: text}, number of rows); 'all_wide.csv' is all servers in one table.
    fanout_session_config is the config of the session the row belongs to. fanout_other_session = 1 marks rows
    of a session that fanout did not start on that server (one created again on the admin pages)."""
    files, rows, cols = {}, [], ['fanout_instance', 'fanout_session_config', 'fanout_other_session']
    for i in st['instances']:
        try:
            text = http(i['url'] + '/api/export_wide', st['rest_key']).decode('utf-8-sig')
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
            # after the database was restarted (e.g. by an automatic system update), the first request of each
            # oTree fails once while it connects again; the second one works
            time.sleep(1)
            text = http(i['url'] + '/api/export_wide', st['rest_key']).decode('utf-8-sig')
        files[f"inst{i['k']}_wide.csv"] = text
        reader = csv.DictReader(io.StringIO(text))
        for c in reader.fieldnames or []:
            if c not in cols:
                cols.append(c)
        ours = i.get('sessions') or [i.get('session_code')]   # sessions created by "up" or by the desk
        for r in reader:
            other = bool(r.get('session.code')) and r['session.code'] not in ours
            r['fanout_instance'] = i['k']
            r['fanout_session_config'] = (r.get('session.config.name') or i['session_config']) if other else i['session_config']
            r['fanout_other_session'] = int(other)
            rows.append(r)
    buf = io.StringIO(newline='')
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    files['all_wide.csv'] = buf.getvalue()
    files.update(long_tables(cols, rows))
    return files, len(rows)


WIDE_COL = re.compile(r'([^.]+)\.(\d+)\.(player|group|subsession)\.(.+)')


def long_tables(cols, rows):
    """The wide table turned long: one file per app, 'long_<app>.csv', with one row per participant and round
    (the shape of oTree's own per-app export). Each row keeps the fanout_ columns and the participant. and
    session. columns of that participant, then round_number, then the player., group. and subsession. fields."""
    fixed = [c for c in cols if not WIDE_COL.fullmatch(c)]
    apps = {}   # app -> {round: {'player.x': wide column}}, in the order of the wide table
    for c in cols:
        m = WIDE_COL.fullmatch(c)
        if m:
            app, rnd, level, field = m.groups()
            apps.setdefault(app, {}).setdefault(int(rnd), {})[f'{level}.{field}'] = c
    files = {}
    for app, rounds in apps.items():
        fields = []
        for by_round in rounds.values():
            fields += [f for f in by_round if f not in fields]
        buf = io.StringIO(newline='')
        w = csv.writer(buf)
        w.writerow(fixed + ['round_number'] + fields)
        for r in rows:
            if not any(c in r for by_round in rounds.values() for c in by_round.values()):
                continue   # this participant's server does not run this app
            for rnd in sorted(rounds):
                w.writerow([r.get(c, '') for c in fixed] + [rnd] + [r.get(rounds[rnd].get(f, ''), '') for f in fields])
        files[f'long_{app}.csv'] = buf.getvalue()
    return files


def export(cfg):
    st = read_state(cfg)
    out_dir = cfg['run_dir'] / 'export'
    out_dir.mkdir(exist_ok=True)
    files, n = collect_export(st)
    for name, text in files.items():
        with open(out_dir / name, 'w', newline='', encoding='utf-8') as f:
            f.write(text)
    print(f"{len(st['instances'])} oTree servers, {n} rows -> {out_dir / 'all_wide.csv'}")


if __name__ == '__main__':
    args = sys.argv[1:]
    fresh = args[1:] and args[-1] == '--fresh' and args[0] == 'up'
    if fresh:
        args = args[:-1]
    if args[:1] == ['reset'] and len(args) == 3:   # reset fanout.toml <id>: from the overview's button
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
        reset(load(args[1]), args[2])
        sys.exit(0)
    if len(args) != 2 or args[0] not in ('up', 'down', 'status', 'export', 'revive', 'watch', 'backup', 'desk', 'unit',
                                         'reset'):
        sys.exit(__doc__)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))  # so that "finally" blocks run when stopped
    if fresh:
        up(load(args[1]), fresh=True)
    else:
        {'up': up, 'down': down, 'status': status, 'export': export, 'revive': revive, 'watch': watch,
         'backup': backup_once, 'desk': restart_desk, 'unit': unit, 'reset': reset}[args[0]](load(args[1]))
