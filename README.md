# otree-fanout

Run many independent [oTree](https://www.otree.org/) servers side by side as one study, without changing oTree.

[日本語の説明はこちら](README.ja.md)

An oTree server handles requests one at a time in a single process. In a study where participants
interact in groups (a public goods game, for example), a few hundred simultaneous participants make
response times grow even when most CPU cores are idle. otree-fanout starts a separate oTree server
for each condition (or several per condition), each with its own database, and puts one entrance,
one overview page and one merged export in front of them. Groups are always formed inside a single
oTree server, so your app code does not change.

![One entrance in front of several independent oTree servers, each with its own database](docs/architecture.png)

- Requires oTree 6.0 (tested with 6.0.14), Python 3.11+ and PostgreSQL
- oTree is not patched. Your project is not edited either: `up` works on a copy, and appends a few
  lines to the copy's `settings.py`

## How it works

**Why one oTree server is not enough.** oTree serves page requests and websocket messages under a
single lock in a single process, so one oTree server uses one CPU core no matter how many the
machine has. Running several processes for the same session does not work for group tasks: the
"everyone has arrived" signal of a wait page only reaches participants in the same process.

**What otree-fanout does instead.** Each condition gets its own oTree server and its own database.
A group never spans two servers, so wait pages and grouping by arrival time work exactly as they do
in a single oTree. With seven conditions, seven cores are in use instead of one.

**How a participant reaches the right server.** Everyone opens the same address. On the first visit
the front desk picks a server (the next one in turn, or the one named by the participant's label),
remembers the choice, and sets a cookie. From then on the public entrance reads the cookie and
passes every request and websocket of that participant straight to that oTree server. Someone who
reopens the link gets the same seat.

![The front desk sets a cookie on the first visit; afterwards the entrance routes by that cookie](docs/routing.png)

**What happens to your project.** `up` copies the project into the working folder and starts the
servers from the copy. The copy's `settings.py` gets a few lines appended (database address, rooms,
debug setting); the original is left untouched.

## Files

| File | Purpose |
|---|---|
| `fanout.py` | `up` (start), `status` (head counts), `export` (merged export), `down` (stop) |
| `desk.py` | the front desk that sends participants to an oTree server, and the overview page |
| `deploy/setup_ubuntu.sh` | prepares an Ubuntu server: PostgreSQL, Caddy, a virtualenv with oTree |
| `example_project/` | a small public goods game for trying things out (intro, groups of four by arrival time, three rounds) |
| `bots.py`, `check_example.py` | load-test bots (no browser) and an export checker for `example_project` |
| `fanout.toml` | example config |

## Usage

```
python fanout.py up     fanout.toml   # start N oTree servers and the front desk; create one session in each
python fanout.py status fanout.toml   # head counts
python fanout.py export fanout.toml   # merge every server's wide export into one CSV
python fanout.py down   fanout.toml   # stop everything
```

Participants get a single link (`<entrance>/join`). The front desk deals them out one by one in the
order of the config, and sends someone who reopens the link back to the same seat on the same
server. If your recruitment platform can pass an ID, add `?participant_label=<ID>`; if not, the desk
issues an ID and remembers it in a cookie.

The merged export has two extra columns, `fanout_instance` and `fanout_session_config`.

## Config (TOML)

```toml
project = "example_project"          # your oTree project
run_dir = "~/otree_run/fanout_run"   # working folder (outside synced folders such as Dropbox)
otree = "otree"                      # the otree command (an absolute path into a virtualenv is safest)
host = "127.0.0.1"
desk_port = 8100                     # front desk and overview
base_port = 8101                     # oTree servers use 8101, 8102, ...
room = "main"
database_url = "postgresql://USER:${FANOUT_DB_PASSWORD}@localhost/fanout_{k}"   # {k} = server number; create the databases first
public_url = "https://exp.example.org"                                          # only when serving participants from outside

[[instance]]                         # participants are dealt out in this order
session_config = "condition_a"
participants = 240

[[instance]]
session_config = "condition_b"
participants = 240
```

## Personal links (the label decides the condition)

If you hand out one link per participant and want to decide the condition yourself, describe the
labels in the config:

```toml
room = "room{k}"            # one room per oTree server: room1, room2, ...
labels = "x{k}{n:04d}"      # labels: x10001, x10002, ...  ({k} = server number, {n} = running number)
labels_per_instance = 3000  # how many labels to issue per server
```

The links look like `<entrance>/room/room1?participant_label=x10001`. The desk reads the label and
sends the participant to that server. Labels that are not on the list, and visits without a label,
are refused. Reopening a link returns to the same seat. If you issue more labels than
`participants` (the number of seats), seats fill in order of arrival and later visitors are told
that the study is full.

## Serving participants from outside

With `public_url` set, `up` writes `run_dir/Caddyfile` for [Caddy](https://caddyserver.com/). The
desk sets a cookie (`fanout_inst=k`) and Caddy routes each request to that oTree server, so
participants see a single address from start to finish.

- A domain name is not required. With `public_url = "https://<IP address>"`, Caddy (2.10 or later,
  from the official repository) obtains a short-lived Let's Encrypt certificate for the IP address.
  The address must be a fixed one, and ports 80 and 443 must be open.
- The overview (`/desk`) asks for a password: user `admin`, password `admin_password` in
  `run_dir/state.json`. Clicking a server number there opens that server's oTree admin pages.
- `deploy/setup_ubuntu.sh N` prepares a fresh Ubuntu server for N oTree servers.

## Things to know

- `up` initializes every database (`otree resetdb`). Point `database_url` at dedicated, empty
  databases, and never run `up` again while a study's data is still only on the server. If
  `settings.py` hard-codes `DATABASE_URL`, the copy sets it back to the configured value, and the
  target is checked before anything is initialized.
- Raise the open-file limit before starting (`ulimit -n 65536`). The default of 1,024 is not enough
  for a few hundred participants on one oTree server.
- Studies with page timeouts (`timeout_seconds`) need PostgreSQL. With SQLite, oTree's automatic
  submission on timeout fails on database locks.
- Grouping by arrival time (`group_by_arrival_time`) only matches people on the same oTree server.
  Splitting one condition over many servers makes people wait longer for a group, and leaves more
  people without one. Measure with one server per condition first, and split only if needed.
- If `settings.py` hard-codes `DEBUG = True`, the copy makes it follow `OTREE_PRODUCTION` again.
  Otherwise participants would see oTree's debug panel.
- Caddy does not reuse connections to oTree (`keepalive off`). oTree closes idle connections after
  five seconds, and a reused connection occasionally fails with a 502.
- "Finished" on the overview counts everyone who reached the last page, including people moved
  there by a timeout. Count completions for analysis from the data.
- `state.json` holds the admin password and the REST key (readable by the owner only).

## Load test

In one test, seven conditions with 320 participants each ran on one 16-vCPU server over HTTPS:
2,232 bots arriving within a minute and playing at human speed, plus real browsers. There were no
failed requests in about 159,000; the median response time was 0.10 s and the slowest request took
2.4 s. One oTree server used up to about three quarters of one core. Your numbers will depend on
your app, so run the bots against your own study before recruiting.

![Response times in the load test: median 0.10 s, 95th percentile 0.55 s, 99th percentile 1.03 s, slowest 2.43 s](docs/response_time.png)

`bots.py` needs two extra packages (`pip install httpx websockets`) and is written for `example_project`. For your own app you will need bots that follow your
pages; `bots.py` is a starting point (it shows how to wait on oTree's wait pages over a websocket).

## License and citation

MIT License. otree-fanout does not include oTree. If you use oTree in research, please cite it:

Chen, D. L., Schonger, M., & Wickens, C. (2016). oTree—An open-source platform for laboratory, online, and field experiments. *Journal of Behavioral and Experimental Finance*, 9, 88–97.

Author: Akira Goto
