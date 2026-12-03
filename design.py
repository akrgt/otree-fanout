"""Design page of otree-fanout: lay out the conditions of a study on a page, write them into the fanout config, and
write a draft of the AsPredicted pre-registration from the same design.

  python design.py fanout.toml [port]       then open http://127.0.0.1:8300/ (this machine only)

The page reads the oTree project named in the config ("project") as text: the session configs in settings.py and
the fields of each app's Player. Nothing of the project is run. "Save" writes the conditions back into the config as
[[instance]] tables, keeps every other setting, and moves the earlier file aside (into _trash_YYYYMMDD/ next to it;
comments in the earlier file are not carried over). "Pre-registration draft" writes the answers to AsPredicted's
questions, with the parts that follow from the design filled in, and a copy of the design with its SHA-256, into
prereg/ next to the config. The draft is a draft: it is a pre-registration only once it is registered.

Per condition: the session config, values handed to the session config (stored as "config" of the instance; oTree
lets a session override these, except name, display_name, app_sequence, num_demo_participants and doc), the levels
of the factors, the seats, and the planned number of participants.
"""
import ast
import datetime
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import sys
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NON_EDITABLE = {'name', 'display_name', 'app_sequence', 'num_demo_participants', 'doc'}   # oTree 6 session.py
LIMIT = 2900   # characters per answer on AsPredicted (their help page)

# The questions of AsPredicted, version 2.00 (its form as of December 2026). (key, question, choices or None).
DATA_CHOICES = ['No, no data have been collected for this study yet.',
                "It's complicated. We have already collected some data but explain in Question 8 why readers may "
                'consider this a valid pre-registration nevertheless.']   # "Yes" is not accepted by AsPredicted
QUESTIONS = [
    ('data', 'Data collection. Have any data been collected for this study already?', DATA_CHOICES),
    ('hypothesis', "Hypothesis. What's the main question being asked or hypothesis being tested in this study?", None),
    ('dv', 'Dependent variable. Describe the key dependent variable(s) specifying how they will be measured.', None),
    ('conditions', 'Conditions. How many and which conditions will participants be assigned to?', None),
    ('analyses', 'Analyses. Specify exactly which analyses you will conduct to examine the main question/hypothesis.', None),
    ('exclusions', 'Outliers and Exclusions. Describe exactly how outliers will be defined and handled, and your '
                   'precise rule(s) for excluding observations.', None),
    ('sample', 'Sample Size. How many observations will be collected or what will determine sample size? '
               'No need to justify decision, but be precise about exactly how the number will be determined.', None),
    ('other', 'Other. Anything else you would like to pre-register? '
              '(e.g., secondary analyses, variables collected for exploratory purposes, unusual analyses planned?)', None),
    ('name', 'Name. Give a title for this AsPredicted pre-registration', None),
    ('type', 'Type of study.', ['Class project or assignment', 'Experiment', 'Survey', 'Observational/archival study', 'Other']),
    ('source', 'Data source.', ['Prolific', 'Credamo', 'CloudResearch Connect', 'CloudResearch Prime Panels',
                                'University lab', 'Field experiment / RCT', 'Other']),
]
# Japanese renderings of the questions and choices, shown on the page and in the draft when the language is ja
# (the answers pasted into AsPredicted stay as written).
QUESTIONS_JA = dict(
    data='データの収集：この研究のデータを，すでに集めましたか？',
    hypothesis='仮説：この研究で問う主な問い，または検証する仮説は何ですか？',
    dv='従属変数：主な従属変数と，その測り方を書いてください．',
    conditions='条件：参加者を，いくつの，どの条件に割り当てますか？',
    analyses='分析：主な問い・仮説を調べるために行う分析を，正確に書いてください．',
    exclusions='外れ値と除外：外れ値をどう定義してどう扱うか，観測を除外する正確な規則を書いてください．',
    sample='標本の大きさ：観測をいくつ集めますか．または，何で標本の大きさを決めますか？'
           '決め方の理由は要りませんが，数をどう決めるかは正確に書いてください．',
    other='そのほか：ほかに事前登録しておきたいことはありますか？（例：副次的な分析，探索のために集める変数，ふつうと違う分析の予定）',
    name='名前：この AsPredicted の事前登録に題を付けてください．',
    type='研究の種類．',
    source='データの出どころ．')
CHOICES_JA = {
    DATA_CHOICES[0]: 'いいえ，この研究のデータはまだ集めていません．',
    DATA_CHOICES[1]: '込み入っている：一部のデータはすでに集めたが，それでも有効な事前登録と読める理由を8番で説明する．',
    'Class project or assignment': '授業の課題・プロジェクト', 'Experiment': '実験', 'Survey': '調査',
    'Observational/archival study': '観察・既存資料の研究', 'Other': 'そのほか', 'University lab': '大学の実験室',
    'Field experiment / RCT': 'フィールド実験・ランダム化比較試験'}
PREREG_KEYS = {q[0] for q in QUESTIONS} | {f'{q[0]}_other' for q in QUESTIONS if q[2] and 'Other' in q[2]}


# ---------------------------------------------------------------- reading the oTree project as text (nothing runs)

def literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return None


def dict_call(node):
    """dict(a=1, ...) or {'a': 1, ...} -> dict of the literal values (others are left out)."""
    if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'dict':
        return {k.arg: literal(k.value) for k in node.keywords if k.arg}
    if isinstance(node, ast.Dict):
        return {literal(k): literal(v) for k, v in zip(node.keys, node.values) if k is not None}
    return None


def read_settings(project):
    """(session configs, defaults) from settings.py, read as text."""
    tree = ast.parse((project / 'settings.py').read_text(encoding='utf-8'))
    configs, defaults = [], {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        name = getattr(node.targets[0], 'id', None)
        if name == 'SESSION_CONFIGS' and isinstance(node.value, ast.List):
            configs = [d for d in map(dict_call, node.value.elts) if d and d.get('name')]
        elif name == 'SESSION_CONFIG_DEFAULTS':
            defaults = dict_call(node.value) or {}
    return configs, defaults


def read_fields(project, app):
    """[(name, kind, label)] of the Player of one app (oTree 5+ __init__.py, or models.py of older apps)."""
    for f in (project / app / '__init__.py', project / app / 'models.py'):
        if not f.exists():
            continue
        try:
            tree = ast.parse(f.read_text(encoding='utf-8'))
        except SyntaxError:
            return []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == 'Player':
                out = []
                for st in node.body:
                    if (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.value, ast.Call)
                            and isinstance(st.value.func, ast.Attribute) and st.value.func.attr.endswith('Field')):
                        label = next((literal(k.value) for k in st.value.keywords if k.arg == 'label'), None)
                        out.append((st.targets[0].id, st.value.func.attr, label if isinstance(label, str) else ''))
                return out
    return []


def read_project(project):
    try:
        configs, defaults = read_settings(project)
    except (OSError, SyntaxError) as e:
        return dict(error=f'{type(e).__name__}: {e}', configs=[], fields={})
    apps = []
    for c in configs:
        apps += [a for a in c.get('app_sequence') or [] if a not in apps]
    return dict(error='', configs=[{k: v for k, v in c.items() if isinstance(v, (str, int, float, bool, list))}
                                   for c in configs],
                defaults={k: v for k, v in defaults.items() if isinstance(v, (str, int, float, bool))},
                fields={a: read_fields(project, a) for a in apps})


# ---------------------------------------------------------------- the design <-> the fanout config

def read_design(raw):
    """The design held in a fanout config: [design] (factors, pre-registration answers) and the [[instance]] tables."""
    d = raw.get('design', {})
    conds = []
    for spec in raw.get('instance', []):
        conds.append(dict(name=spec.get('name') or spec.get('session_config', ''), session_config=spec.get('session_config', ''),
                          seats=spec.get('participants', 0), planned_n=spec.get('planned_n', ''),
                          levels=dict(spec.get('levels', {})), config=dict(spec.get('config', {})),
                          extra={k: v for k, v in spec.items()
                                 if k not in ('name', 'session_config', 'participants', 'planned_n', 'levels', 'config')}))
    prereg = dict(d.get('prereg', {}))
    if prereg.get('secondary'):   # written for the questions before version 2.00: secondary analyses go to "Other"
        prereg['other'] = '\n\n'.join(x for x in (prereg.pop('secondary'), prereg.get('other', '')) if x)
    prereg.setdefault('type', 'Experiment')
    return dict(title=d.get('title', ''), factors=d.get('factors', []), assignment=d.get('assignment', ''),
                stopping=d.get('stopping', ''), dv=d.get('dv', []), prereg=prereg, conditions=conds)


def check(design, project_info):
    """List of problems (empty = fine)."""
    bad, names = [], set()
    known = {c['name'] for c in project_info['configs']}
    factor_levels = {f['name']: f['levels'] for f in design['factors']}
    if not design['conditions']:
        bad.append('no_conditions')
    for n, c in enumerate(design['conditions'], 1):
        if not c['name'] or c['name'] in names:
            bad.append(f'name:{n}')
        names.add(c['name'])
        if known and c['session_config'] not in known:
            bad.append(f'config:{n}')
        if not isinstance(c['seats'], int) or not 1 <= c['seats'] <= 100000:
            bad.append(f'seats:{n}')
        if c['planned_n'] != '' and (not isinstance(c['planned_n'], int) or not 1 <= c['planned_n'] <= c['seats']):
            bad.append(f'planned:{n}')
        if set(c['config']) & NON_EDITABLE:
            bad.append(f'value:{n}')
        for f, lv in c['levels'].items():
            if f not in factor_levels or lv not in factor_levels[f]:
                bad.append(f'level:{n}')
    for f in design['factors']:
        if not f['name'] or len(set(f['levels'])) != len(f['levels']) or not f['levels']:
            bad.append(f'factor:{f["name"]}')
    return bad


def toml_key(k):
    return k if re.fullmatch(r'[A-Za-z0-9_-]+', k) else json.dumps(k, ensure_ascii=False)


def toml_value(v):
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)   # a JSON string is a valid TOML basic string
    if isinstance(v, list):
        return '[' + ', '.join(toml_value(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{' + ', '.join(f'{toml_key(k)} = {toml_value(x)}' for k, x in v.items()) + '}'
    raise TypeError(f'cannot write {type(v).__name__} to TOML')


def to_toml(data, prefix=''):
    """A small TOML writer for what a fanout config holds: scalars, lists, tables and arrays of tables."""
    lines, tables = [], []
    for k, v in data.items():
        if isinstance(v, dict) and v and all(isinstance(x, dict) for x in v.values()) and prefix + k != 'design':
            tables.append((k, v))
        elif isinstance(v, dict) and (prefix or k in ('design', 'backup', 'messages', 'dashboard')):
            tables.append((k, v))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            tables.append((k, v))
        else:
            lines.append(f'{toml_key(k)} = {toml_value(v)}')
    out = '\n'.join(lines) + ('\n' if lines else '')
    for k, v in tables:
        name = prefix + toml_key(k)
        if isinstance(v, list):
            for item in v:
                out += f'\n[[{name}]]\n' + to_toml(item, name + '.').lstrip('\n')
        else:
            simple = {a: b for a, b in v.items() if not isinstance(b, dict) or not b or prefix + k == 'design'}
            inner = {a: b for a, b in v.items() if a not in simple}
            out += f'\n[{name}]\n' + to_toml(simple, name + '.').lstrip('\n')
            for a, b in inner.items():
                out += to_toml({a: b}, name + '.')
    return out


def config_text(raw, design):
    """The fanout config with the conditions of the design as [[instance]] and the design as [design]."""
    new = {k: v for k, v in raw.items() if k not in ('instance', 'design', 'dashboard', 'backup', 'messages')}
    new['instance'] = []
    for c in design['conditions']:
        spec = {'name': c['name'], 'session_config': c['session_config'], 'participants': c['seats']}
        if c['planned_n'] != '':
            spec['planned_n'] = c['planned_n']
        spec.update(c.get('extra', {}))
        if c['levels']:
            spec['levels'] = c['levels']
        if c['config']:
            spec['config'] = c['config']
        new['instance'].append(spec)
    for k in ('backup', 'messages', 'dashboard'):
        if k in raw:
            new[k] = raw[k]
    new['design'] = {k: design[k] for k in ('title', 'assignment', 'stopping', 'dv') if design.get(k)}
    if design['factors']:
        new['design']['factors'] = design['factors']
    new['design']['prereg'] = {k: v for k, v in design['prereg'].items() if v}
    text = to_toml(new)
    assert read_design(tomllib.loads(text))['conditions'] == [
        dict(c, extra=c.get('extra', {})) for c in design['conditions']], 'the config written does not read back the same'
    return text


# ---------------------------------------------------------------- the pre-registration draft

def canonical(design):
    keep = {k: design[k] for k in ('title', 'factors', 'assignment', 'stopping', 'dv', 'prereg')}
    keep['conditions'] = [{k: c[k] for k in ('name', 'session_config', 'seats', 'planned_n', 'levels', 'config')}
                          for c in design['conditions']]
    return json.dumps(keep, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def eval_product(numbers):
    out = 1
    for n in numbers:
        out *= n
    return out


def auto_answers(design, info):
    """The answers that follow from the design (the researcher can add to each)."""
    by_name = {c['name']: c for c in info['configs']}
    fields = {(a, f[0]): f for a, fs in info['fields'].items() for f in fs}
    conds = design['conditions']
    lines = []
    for c in conds:
        sc = by_name.get(c['session_config'], {})
        what = [f'{f}: {lv}' for f, lv in c['levels'].items()]
        what += [f'{k} = {v}' for k, v in c['config'].items()]
        shown = sc.get('display_name') or c['session_config']
        lines.append(f'- {c["name"]} ({shown}' + (f'; {", ".join(what)}' if what else '') + ')')
    factors = design['factors']
    # "a 2 x 3 design" only when every combination of the levels is one of the conditions (and nothing else)
    combos = {tuple(c['levels'].get(f['name']) for f in factors) for c in conds}
    full = factors and len(conds) == len(combos) == eval_product(len(f['levels']) for f in factors) and \
        all(None not in x for x in combos)
    listed = '; '.join(f'{f["name"]} = {", ".join(f["levels"])}' for f in factors)
    head = (f'Participants will be assigned to one of {len(conds)} conditions'
            + (f' ({" x ".join(str(len(f["levels"])) for f in factors)} design; {listed})' if full else
               f' (factors: {listed})' if factors else '') + ':')
    conditions = head + '\n' + '\n'.join(lines) + ('\n' + design['assignment'] if design['assignment'] else '')
    planned = [c['planned_n'] for c in conds if c['planned_n'] != '']
    if planned and len(planned) == len(conds):
        same = len(set(planned)) == 1
        sample = (f'We will collect {planned[0]} participants per condition ({sum(planned)} in total).' if same else
                  'We will collect, per condition: ' + ', '.join(f'{c["name"]} {c["planned_n"]}' for c in conds)
                  + f' ({sum(planned)} in total).')
    else:
        sample = ''
    sample += (' ' if sample else '') + (design['stopping'] or '')
    dv = []
    for key in design['dv']:
        app, _, name = key.partition('.')
        f = fields.get((app, name))
        dv.append(f'- {app}.{name}' + (f' ({f[1]}; "{f[2]}")' if f and f[2] else f' ({f[1]})' if f else ''))
    return dict(conditions=conditions.strip(), sample=sample.strip(), dv='\n'.join(dv))


def draft(design, info, cfg_path, lang='en'):
    auto = auto_answers(design, info)
    stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    text = canonical(design)
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    out = [f'# AsPredicted draft: {design["title"] or cfg_path.stem}', '',
           f'Written by otree-fanout design.py on {stamp} from {cfg_path.name}. Design SHA-256: {digest}', '',
           'This is a draft for the AsPredicted questions version 2.00. Each answer may have at most '
           f'{LIMIT} characters.', '']
    answers = {}
    for key, q, choices in QUESTIONS:
        own = design['prereg'].get(key, '').strip()
        if choices:
            answers[key] = own + (f': {design["prereg"].get(key + "_other", "").strip()}' if own == 'Other' else '')
        elif key == 'name':
            answers[key] = own or design['title']
        else:
            answers[key] = '\n\n'.join(p for p in (auto.get(key, ''), own) if p)
        n = len(answers[key])
        empty = ('(blank: AsPredicted will read "Nothing else to pre-register.")' if key == 'other' else
                 '(not chosen yet)' if choices else '(not written yet)')
        out += [f'## {len(answers)}) {q}', ''] + ([f'（訳）{QUESTIONS_JA[key]}', ''] if lang == 'ja' else [])
        out += [answers[key] or empty, ''] + ([f'（訳）{CHOICES_JA[own]}', ''] if choices and lang == 'ja' and own in CHOICES_JA else [])
        if not choices:
            out += [f'({n} characters' + (', OVER THE LIMIT' if n > LIMIT else '') + ')', '']
    return '\n'.join(out), digest, text, answers


# ---------------------------------------------------------------- the page

WORDS = dict(
    ja=dict(title='実験の設計', intro='条件を組み，設定ファイルと事前登録の下書き（AsPredicted）を書き出します．'
                                   'アプリは読むだけで，動かしません．',
            project='oTree のプロジェクト', configs='セッション設定', factors='要因と水準', f_name='要因の名前',
            f_levels='水準（カンマ区切り）', f_add='要因を足す', f_del='消す', cross='すべての組み合わせで条件を作る',
            cross_note='今の条件の表は置き換わります．', conds='条件', c_name='条件の名前', c_config='セッション設定',
            c_levels='水準', c_values='渡す値（1行に 名前=値）', c_seats='席', c_planned='計画人数', c_add='条件を足す',
            c_del='消す', up='上へ', total='合計', design_more='割り当てと止める規則',
            assignment='割り当て方（参加者がどの条件に入るか）', stopping='止める規則（何人集めたら止めるか）',
            dv='従属変数（アプリの player の変数から選ぶ）', prereg='事前登録の下書き（AsPredicted）',
            prereg_note='自動の部分は設計から作ります．欄に書いたことは，その後ろに足されます．登録するまでは下書きです．',
            auto='設計から作る部分', own='書き足す部分', chars='{n} 字', over='上限 {m} 字を超えています',
            save='設定ファイルに保存', save_note='前のファイルは隣の _trash_YYYYMMDD/ に移します（前のファイルのコメントは引き継ぎません）．',
            write='事前登録の下書きを書き出す', saved='保存しました：{p}（前のファイル：{o}）', wrote='書き出しました：{p}',
            fix='直してください：', err=dict(no_conditions='条件がありません', name='条件の名前が空か重複しています（{n}行目）',
                                         config='セッション設定がプロジェクトにありません（{n}行目）',
                                         seats='席は1以上の整数にしてください（{n}行目）',
                                         planned='計画人数は1以上で席以下の整数にしてください（{n}行目）',
                                         value='oTree が変えさせない値です（name・display_name・app_sequence・'
                                               'num_demo_participants・doc）（{n}行目）',
                                         level='水準が要因の水準にありません（{n}行目）',
                                         factor='要因の名前か水準がおかしいです（{n}）'),
            noproject='プロジェクトを読めませんでした：{e}', none='（なし）', display='表示名', apps='アプリ',
            values='値', unsaved='保存していない変更があります'),
    en=dict(title='Study design', intro='Lay out the conditions, then write the fanout config and a draft of the '
                                        'AsPredicted pre-registration. The apps are read, not run.',
            project='oTree project', configs='Session configs', factors='Factors and levels', f_name='Factor',
            f_levels='Levels (comma-separated)', f_add='Add a factor', f_del='Remove',
            cross='Make one condition per combination', cross_note='This replaces the table of conditions.',
            conds='Conditions', c_name='Condition', c_config='Session config', c_levels='Levels',
            c_values='Values handed to the session config (one name=value per line)', c_seats='Seats',
            c_planned='Planned N', c_add='Add a condition', c_del='Remove', up='Up', total='Total',
            design_more='Assignment and stopping rule',
            assignment='How participants are assigned to conditions', stopping='When data collection stops',
            dv='Dependent variables (fields of the apps\' Player)', prereg='Pre-registration draft (AsPredicted)',
            prereg_note='The automatic part follows from the design; what you write is added after it. It is a draft '
                        'until it is registered.',
            auto='From the design', own='Your text', chars='{n} characters', over='over the limit of {m}',
            save='Save to the config', save_note='The earlier file is moved into _trash_YYYYMMDD/ next to it '
                                                 '(its comments are not carried over).',
            write='Write the pre-registration draft', saved='Saved: {p} (earlier file: {o})', wrote='Written: {p}',
            fix='Please fix:', err=dict(no_conditions='There are no conditions', name='Condition {n}: name empty or used twice',
                                        config='Condition {n}: the session config is not in the project',
                                        seats='Condition {n}: seats must be a whole number of 1 or more',
                                        planned='Condition {n}: planned N must be from 1 to the number of seats',
                                        value='Condition {n}: oTree does not let a session change name, display_name, '
                                              'app_sequence, num_demo_participants or doc',
                                        level='Condition {n}: a level that the factor does not have',
                                        factor='Factor {n}: name or levels are not right'),
            noproject='The project could not be read: {e}', none='(none)', display='Display name', apps='Apps',
            values='Values', unsaved='There are unsaved changes'))

JS = r'''
const W = DATA.words, PROJ = DATA.project, TOKEN = DATA.token;
let D = DATA.design, dirty = false;
const $ = s => document.querySelector(s), esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function touch() { dirty = true; $('#unsaved').textContent = W.unsaved; }
window.onbeforeunload = () => dirty ? true : undefined;
function valuesText(cfg) { return Object.entries(cfg).map(([k, v]) => k + '=' + (typeof v === 'string' ? v : JSON.stringify(v))).join('\n'); }
function parseValues(t) {
  const out = {};
  for (const line of t.split('\n')) {
    const i = line.indexOf('='); if (i < 1) continue;
    const k = line.slice(0, i).trim(), s = line.slice(i + 1).trim();
    let v = s; if (/^-?\d+$/.test(s)) v = parseInt(s); else if (/^-?\d*\.\d+$/.test(s)) v = parseFloat(s);
    else if (s === 'true' || s === 'false') v = s === 'true';
    out[k] = v;
  }
  return out;
}
function render() {
  const cfgs = PROJ.configs.map(c => c.name);
  let h = '<table class="t"><tr><th>' + W.f_name + '<th>' + W.f_levels + '<th></tr>';
  D.factors.forEach((f, i) => { h += `<tr><td><input data-f="${i}" data-k="name" value="${esc(f.name)}">` +
    `<td><input class="wide" data-f="${i}" data-k="levels" value="${esc(f.levels.join(', '))}">` +
    `<td><button data-fdel="${i}">${W.f_del}</button></tr>`; });
  h += '</table><button id="fadd">' + W.f_add + '</button> ' +
       (D.factors.length ? '<button id="cross">' + W.cross + '</button> <small>' + W.cross_note + '</small>' : '');
  $('#factors').innerHTML = h;
  let c = '<table class="t"><tr><th>#<th>' + W.c_name + '<th>' + W.c_config + (D.factors.length ? '<th>' + W.c_levels : '') +
          '<th>' + W.c_values + '<th>' + W.c_seats + '<th>' + W.c_planned + '<th></tr>';
  D.conditions.forEach((x, i) => {
    c += `<tr><td>${i + 1}<td><input data-c="${i}" data-k="name" value="${esc(x.name)}">` +
      `<td><select data-c="${i}" data-k="session_config">` +
      (cfgs.includes(x.session_config) || !x.session_config ? '' : `<option selected>${esc(x.session_config)}</option>`) +
      cfgs.map(n => `<option ${n === x.session_config ? 'selected' : ''}>${esc(n)}</option>`).join('') + '</select>';
    if (D.factors.length) c += '<td>' + D.factors.map(f => `<label>${esc(f.name)} <select data-c="${i}" data-lv="${esc(f.name)}">` +
      '<option></option>' + f.levels.map(l => `<option ${x.levels[f.name] === l ? 'selected' : ''}>${esc(l)}</option>`).join('') +
      '</select></label>').join('<br>');
    c += `<td><textarea rows="2" data-c="${i}" data-k="config">${esc(valuesText(x.config))}</textarea>` +
      `<td><input class="n" data-c="${i}" data-k="seats" value="${esc(x.seats)}">` +
      `<td><input class="n" data-c="${i}" data-k="planned_n" value="${esc(x.planned_n)}">` +
      `<td><button data-cup="${i}">${W.up}</button> <button data-cdel="${i}">${W.c_del}</button></tr>`;
  });
  const sum = k => D.conditions.reduce((a, x) => a + (parseInt(x[k]) || 0), 0);
  c += `<tr><td><td>${W.total}<td>${D.factors.length ? '<td>' : ''}<td><td class="n">${sum('seats')}<td class="n">${sum('planned_n')}<td></tr></table>` +
       '<button id="cadd">' + W.c_add + '</button>';
  $('#conds').innerHTML = c;
  $('#assignment').value = D.assignment; $('#stopping').value = D.stopping;
  let dv = '';
  for (const [app, fs] of Object.entries(PROJ.fields)) {
    if (!fs.length) continue;
    dv += `<details><summary>${esc(app)} (${fs.length})</summary>` + fs.map(f => {
      const key = app + '.' + f[0];
      return `<label class="dv"><input type="checkbox" data-dv="${esc(key)}" ${D.dv.includes(key) ? 'checked' : ''}> ${esc(f[0])} <small>${esc(f[1])} ${esc(f[2])}</small></label>`;
    }).join('') + '</details>';
  }
  $('#dv').innerHTML = dv || W.none;
  preview();
}
async function preview() {
  const r = await fetch('/api/preview', {method: 'POST', headers: {'X-Token': TOKEN}, body: JSON.stringify(D)});
  const p = await r.json();
  $('#errors').innerHTML = p.errors.length ? '<div class="w">' + W.fix + '<br>' + p.errors.map(esc).join('<br>') + '</div>' : '';
  let h = '';
  p.questions.forEach(([key, q, choices], i) => {
    const n = p.answers[key].length;
    h += `<div class="q"><b>${i + 1}) ${esc(q)}</b>` + (p.ja ? `<div class="ja">${esc(p.ja[key])}</div>` : '<br>');
    if (choices) {
      h += `<select data-p="${key}"><option value=""></option>` + choices.map(c => `<option value="${esc(c)}" ${D.prereg[key] === c ? 'selected' : ''}>${esc(c)}${p.ja && p.choices_ja[c] ? '（' + esc(p.choices_ja[c]) + '）' : ''}</option>`).join('') + '</select>';
      if (choices.includes('Other') && D.prereg[key] === 'Other') h += ` <input data-p="${key}_other" value="${esc(D.prereg[key + '_other'] || '')}">`;
      h += '</div>'; return;
    }
    if (key === 'name') {
      h += `<input class="wide" data-p="name" placeholder="${esc(D.title)}" value="${esc(D.prereg.name || '')}"></div>`; return;
    }
    h += (p.auto[key] ? `<div class="auto"><small>${W.auto}</small><pre>${esc(p.auto[key])}</pre></div>` : '') +
      `<div><small>${W.own}</small></div><textarea rows="3" data-p="${key}">${esc(D.prereg[key] || '')}</textarea>` +
      `<small class="${n > p.limit ? 'w' : ''}">${W.chars.replace('{n}', n)}${n > p.limit ? '　' + W.over.replace('{m}', p.limit) : ''}</small></div>`;
  });
  $('#prereg').innerHTML = h;
}
document.addEventListener('change', e => {
  const t = e.target, d = t.dataset;
  if (d.f !== undefined) { const f = D.factors[+d.f]; if (d.k === 'levels') f.levels = t.value.split(',').map(s => s.trim()).filter(Boolean); else f[d.k] = t.value.trim(); }
  else if (d.lv !== undefined) { const x = D.conditions[+d.c]; if (t.value) x.levels[d.lv] = t.value; else delete x.levels[d.lv]; }
  else if (d.c !== undefined) { const x = D.conditions[+d.c];
    if (d.k === 'config') x.config = parseValues(t.value);
    else if (d.k === 'seats' || d.k === 'planned_n') x[d.k] = t.value.trim() === '' ? '' : (/^\d+$/.test(t.value.trim()) ? parseInt(t.value) : t.value);
    else x[d.k] = t.value.trim(); }
  else if (d.dv !== undefined) { if (t.checked) D.dv.push(d.dv); else D.dv = D.dv.filter(k => k !== d.dv); }
  else if (d.p !== undefined) { D.prereg[d.p] = t.value; }
  else if (t.id === 'assignment' || t.id === 'stopping') { D[t.id] = t.value; }
  else return;
  touch(); render();
});
document.addEventListener('click', async e => {
  const d = e.target.dataset, id = e.target.id;
  if (id === 'fadd') D.factors.push({name: '', levels: []});
  else if (d.fdel !== undefined) { const f = D.factors.splice(+d.fdel, 1)[0]; D.conditions.forEach(x => delete x.levels[f.name]); }
  else if (id === 'cross') {
    let rows = [{}];
    for (const f of D.factors) rows = rows.flatMap(r => f.levels.map(l => ({...r, [f.name]: l})));
    const first = D.conditions[0] || {session_config: PROJ.configs[0]?.name || '', seats: 0, planned_n: ''};
    D.conditions = rows.map(lv => ({name: Object.values(lv).join('_'), session_config: first.session_config, seats: first.seats,
                                    planned_n: first.planned_n, levels: lv, config: {}, extra: {}}));
  }
  else if (id === 'cadd') D.conditions.push({name: '', session_config: PROJ.configs[0]?.name || '', seats: 0, planned_n: '', levels: {}, config: {}, extra: {}});
  else if (d.cdel !== undefined) D.conditions.splice(+d.cdel, 1);
  else if (d.cup !== undefined && +d.cup > 0) { const i = +d.cup; [D.conditions[i - 1], D.conditions[i]] = [D.conditions[i], D.conditions[i - 1]]; }
  else if (id === 'save' || id === 'write') {
    const r = await fetch('/api/' + id, {method: 'POST', headers: {'X-Token': TOKEN}, body: JSON.stringify(D)});
    const p = await r.json();
    $('#result').innerHTML = p.ok ? '<div class="ok">' + esc(p.message) + '</div>' : '<div class="w">' + W.fix + '<br>' + p.errors.map(esc).join('<br>') + '</div>';
    if (p.ok && id === 'save') { dirty = false; $('#unsaved').textContent = ''; }
    return;
  }
  else return;
  touch(); render();
});
render();
'''

CSS = ('body{font:15px/1.5 -apple-system,"Hiragino Sans",sans-serif;margin:16px;color:#222;background:#fff;max-width:1200px}'
       'h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:18px 0 6px}section{border:1px solid #e2e2e2;'
       'border-radius:8px;padding:10px 12px;margin:10px 0}table.t{border-collapse:collapse;width:100%;font-size:13px}'
       '.t td,.t th{padding:3px 5px;text-align:left;vertical-align:top;border-bottom:1px solid #eee}'
       'input,select,textarea{font:inherit;font-size:13px;padding:2px 4px}input.n{width:5em;text-align:right}'
       'td.n{text-align:right}input.wide{width:95%}textarea{width:95%}button{font:inherit;font-size:13px;'
       'padding:3px 10px;margin:4px 4px 0 0;border:1px solid #999;border-radius:6px;background:#fff;cursor:pointer}'
       'button:hover{background:#f2f2f2}button.main{font-weight:600;padding:6px 16px}.w{color:#c0352b}'
       '.ok{color:#1a7f37}small{color:#666}.q{margin:10px 0}.auto pre{background:#f6f8fa;padding:6px 8px;'
       'white-space:pre-wrap;margin:2px 0 6px;font-size:13px}label.dv{display:block;font-size:13px}'
       'details{margin:4px 0}code{background:#f6f8fa;padding:0 4px}.ja{color:#555;font-size:13px;margin:0 0 3px}'
       'select{max-width:100%}')


def page(state):
    e = html.escape
    w = state['words']
    info = state['project']
    rows = ''.join(f'<tr><td>{e(c["name"])}<td>{e(str(c.get("display_name", "")))}<td>{e(", ".join(c.get("app_sequence") or []))}'
                   f'<td>{e(", ".join(f"{k}={v}" for k, v in c.items() if k not in ("name", "display_name", "app_sequence", "doc")))}</tr>'
                   for c in info['configs'])
    data = json.dumps(dict(words=w, project=info, design=state['design'], token=state['token']), ensure_ascii=False)
    data = data.replace('</', '<\\/')   # no "</script>" inside the script (outside the f-string, for Python 3.11)
    return (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(w["title"])}</title><style>{CSS}</style><h1>{e(w["title"])}</h1><small>{e(w["intro"])}</small>'
            f'<section><h2>{e(w["project"])}</h2><code>{e(str(state["project_path"]))}</code>'
            + (f'<div class="w">{e(w["noproject"].format(e=info["error"]))}</div>' if info['error'] else '')
            + f'<details><summary>{e(w["configs"])} ({len(info["configs"])})</summary><table class="t"><tr><th>name<th>'
              f'{e(w["display"])}<th>{e(w["apps"])}<th>{e(w["values"])}</tr>{rows}</table></details></section>'
            f'<section><h2>{e(w["factors"])}</h2><div id="factors"></div></section>'
            f'<section><h2>{e(w["conds"])}</h2><div id="conds"></div></section>'
            f'<section><h2>{e(w["design_more"])}</h2><div><small>{e(w["assignment"])}</small></div><textarea id="assignment" rows="2"></textarea>'
            f'<div><small>{e(w["stopping"])}</small></div><textarea id="stopping" rows="2"></textarea></section>'
            f'<section><h2>{e(w["dv"])}</h2><div id="dv"></div></section>'
            f'<section><h2>{e(w["prereg"])}</h2><small>{e(w["prereg_note"])}</small><div id="prereg"></div></section>'
            f'<div id="errors"></div><div id="result"></div><span id="unsaved" class="w"></span><br>'
            f'<button class="main" id="save">{e(w["save"])}</button><button class="main" id="write">{e(w["write"])}</button>'
            f'<br><small>{e(w["save_note"])}</small>'
            f'<script>const DATA = {data};{JS}</script>')


def errors_text(bad, w):
    out = []
    for b in bad:
        kind, _, n = b.partition(':')
        out.append(w['err'][kind].format(n=n))
    return out


def clean_design(d):
    """The design posted by the page, in the shape read_design returns (nothing else is kept)."""
    as_int = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else ('' if v in ('', None) else v)  # noqa: E731
    conds = []
    for c in d.get('conditions', []):
        conds.append(dict(name=str(c.get('name', '')).strip(), session_config=str(c.get('session_config', '')),
                          seats=as_int(c.get('seats', 0)), planned_n=as_int(c.get('planned_n', '')),
                          levels={str(k): str(v) for k, v in (c.get('levels') or {}).items() if v != ''},
                          config={str(k): v for k, v in (c.get('config') or {}).items()
                                  if isinstance(v, (str, int, float, bool))},
                          extra={k: v for k, v in (c.get('extra') or {}).items() if isinstance(v, (str, int, float, bool, list))}))
    return dict(title=str(d.get('title', '')), assignment=str(d.get('assignment', '')), stopping=str(d.get('stopping', '')),
                factors=[dict(name=str(f.get('name', '')).strip(), levels=[str(x) for x in f.get('levels', [])])
                         for f in d.get('factors', [])],
                dv=[str(x) for x in d.get('dv', [])],
                prereg={k: str(v) for k, v in (d.get('prereg') or {}).items() if k in PREREG_KEYS},
                conditions=conds)


def serve(cfg_path, port):
    raw = tomllib.loads(cfg_path.read_text(encoding='utf-8'))
    project = (cfg_path.parent / os.path.expanduser(raw.get('project', '.'))).resolve()
    lang = raw.get('dashboard', {}).get('language', 'en')
    state = dict(words=WORDS.get(lang, WORDS['en']), project=read_project(project), project_path=project,
                 design=read_design(raw), token=secrets.token_urlsafe(16))
    state['design']['title'] = state['design']['title'] or raw.get('dashboard', {}).get('title', '')

    class H(BaseHTTPRequestHandler):
        def send(self, code, body, ctype='application/json'):
            b = body.encode('utf-8') if isinstance(body, str) else body
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(b)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path != '/':
                return self.send(404, '{}')
            self.send(200, page(state), 'text/html; charset=utf-8')

        def do_POST(self):
            # a custom header cannot be sent from another site without the browser asking first; this page only
            if self.headers.get('X-Token') != state['token'] or self.path not in ('/api/preview', '/api/save', '/api/write'):
                return self.send(403, '{}')
            size = int(self.headers.get('Content-Length') or 0)
            if size > 2_000_000:
                return self.send(413, '{}')
            design = clean_design(json.loads(self.rfile.read(size) or b'{}'))
            w, info = state['words'], state['project']
            bad = errors_text(check(design, info), w)
            if self.path == '/api/preview':
                auto = auto_answers(design, info)
                _, _, _, answers = draft(design, info, cfg_path, lang)
                ja = lang == 'ja'
                return self.send(200, json.dumps(dict(errors=bad, auto=auto, answers=answers, questions=QUESTIONS, limit=LIMIT,
                                                      ja=QUESTIONS_JA if ja else None, choices_ja=CHOICES_JA if ja else {}),
                                                 ensure_ascii=False))
            if bad:
                return self.send(200, json.dumps(dict(ok=False, errors=bad), ensure_ascii=False))
            now = datetime.datetime.now()
            if self.path == '/api/save':
                current = tomllib.loads(cfg_path.read_text(encoding='utf-8'))
                text = config_text(current, design)
                trash = cfg_path.parent / f'_trash_{now:%Y%m%d}'
                trash.mkdir(exist_ok=True)
                old = trash / f'{cfg_path.name}.before_design_{now:%H%M%S}'
                shutil.copy2(cfg_path, old)
                tmp = cfg_path.with_suffix('.toml.tmp')
                tmp.write_text(f'# Written by otree-fanout design.py on {now:%Y-%m-%d %H:%M}; the earlier file is {old}\n'
                               + text, encoding='utf-8')
                os.replace(tmp, cfg_path)
                state['design'] = design
                return self.send(200, json.dumps(dict(ok=True, message=w['saved'].format(p=cfg_path, o=old)),
                                                 ensure_ascii=False))
            text, digest, snapshot, _ = draft(design, info, cfg_path, lang)
            out = cfg_path.parent / 'prereg'
            out.mkdir(exist_ok=True)
            base = f'{cfg_path.stem}_{now:%Y%m%d_%H%M%S}'
            (out / f'{base}_aspredicted_draft.md').write_text(text, encoding='utf-8')
            (out / f'{base}_design.json').write_text(
                json.dumps(dict(sha256=digest, written=f'{now:%Y-%m-%d %H:%M:%S}', config=cfg_path.name,
                                design=json.loads(snapshot)), ensure_ascii=False, indent=1), encoding='utf-8')
            self.send(200, json.dumps(dict(ok=True, message=w['wrote'].format(p=out / f'{base}_aspredicted_draft.md')),
                                      ensure_ascii=False))

        def log_message(self, *a):
            pass

    print(f'Design page: http://127.0.0.1:{port}/   (this machine only; stop with Ctrl-C)', flush=True)
    ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    serve(Path(sys.argv[1]).resolve(), int(sys.argv[2]) if len(sys.argv) == 3 else 8300)
