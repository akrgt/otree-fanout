"""Check the merged export (all_wide.csv) of example_project, group by group.

  python check_example.py <all_wide.csv> [bots.csv]
"""
import collections
import csv
import sys

ROUNDS = (1, 2, 3)
rows = list(csv.DictReader(open(sys.argv[1], encoding='utf-8')))
started = [r for r in rows if r['participant.visited'] == '1']
groups = collections.defaultdict(list)
for r in started:
    if r['pgg.1.player.contribution'] != '':
        groups[(r['fanout_instance'], r['pgg.1.group.id_in_subsession'])].append(r)
size_ok = sum_ok = clean = 0
for key, rs in sorted(groups.items()):
    n_auto = sum(r[f'pgg.{t}.player.auto_filled'] == '1' for r in rs for t in ROUNDS)
    ok = all(rs[0][f'pgg.{t}.group.total'] != '' and
             int(rs[0][f'pgg.{t}.group.total']) == sum(int(r[f'pgg.{t}.player.contribution']) for r in rs)
             for t in ROUNDS)
    size_ok += len(rs) == 4
    sum_ok += ok
    clean += ok and n_auto == 0
    if n_auto or not ok or len(rs) != 4:
        print(f'  oTree {key[0]} group {key[1]} ({rs[0]["fanout_session_config"]}): size {len(rs)}, auto-filled answers {n_auto}, '
              f'totals match {ok}, pages reached {[r["participant._current_page_name"] for r in rs]}')
finished = sum(r['participant._current_page_name'] == 'Finish' for r in started)
print(f'rows {len(rows)}, started {len(started)}, groups {len(groups)} (groups of 4: {size_ok}, totals match in all rounds: {sum_ok}, '
      f'finished with no auto-filled answer: {clean}), reached Finish: {finished}')
by = collections.Counter((r['fanout_session_config'], r['fanout_instance']) for r in started)
print('started, by session config and oTree server:', dict(sorted(by.items())))
if len(sys.argv) > 2:
    bots = list(csv.DictReader(open(sys.argv[2], encoding='utf-8')))
    labels = {r['participant.label'] for r in started}
    print(f'bots {len(bots)}, found in the export {sum(b["label"] in labels for b in bots)}, '
          f'bots that reached Finish {sum(b["end"] == "Finish" for b in bots)}')
