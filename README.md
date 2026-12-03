# otree-fanout

Run a large [oTree](https://www.otree.org/) study as several independent oTree servers on one machine,
behind one participant link, with one monitoring page and one combined data file. oTree itself is not changed.

[日本語の説明はこちら](README.ja.md)

**The problem.** One oTree server works through participants' page loads and live updates one at a
time, on a single CPU core. When a few hundred people take part at the same moment in a study with
groups (a public goods game, for example), pages get slow, even if the machine has many idle cores.

**What this tool does.** It starts one oTree server per condition, each with its own database, on
the same machine. Participants all open the same link and are sent to one of the servers.
You watch all servers on one page and download one merged CSV at the end.

![One entrance in front of several independent oTree servers, each with its own database](docs/architecture.png)

**Is it for you?**

- Yes, if your participants can be divided into separate pools that never interact with each other
  (typically: one pool per condition), and you expect more simultaneous participants than one oTree
  server handles comfortably. In our test, one oTree server with 320 simultaneous participants used
  about three quarters of a CPU core (see [Load test](#load-test)).
- No, if participants who are on different oTree servers must be able to meet in one group or one
  market. Groups cannot span servers. With one server per condition, everyone in a condition is on
  the same server, so one group or one market within a condition works (that server uses one core).
- It runs on a Linux server that you manage yourself (for example a cloud virtual machine with
  Ubuntu). It is not an add-on for Heroku or oTree Hub.

Requires oTree 6.0 (tested with 6.0.14) and Python 3.11+, on Linux or macOS (not Windows, except
inside WSL). A real study also needs PostgreSQL; the quick trial below does not.

## What you see while the study runs

One page lists every server: how many participants were assigned, have started, are active, are
waiting, have gone idle, have finished, and which pages they are on. Clicking a server number
opens that server's ordinary oTree admin pages.

![The overview page: head counts by session config and by oTree server](docs/overview.png)

## Try it on your own computer (5 minutes)

This runs the bundled example (a small public goods game, two conditions) with simulated
participants, on Linux or macOS. No PostgreSQL or web server is needed for this trial.

```
git clone https://github.com/akrgt/otree-fanout.git
cd otree-fanout
pip install "otree==6.0.14" httpx websockets
python fanout.py up fanout.toml          # starts two oTree servers and the front desk
python bots.py --desk http://127.0.0.1:8100 --n 16 --out bots_out   # 16 simulated participants
python fanout.py status fanout.toml      # head counts
python fanout.py export fanout.toml      # one merged CSV
python fanout.py down fanout.toml        # stop everything
```

While it runs (that is, before `down`), open `http://127.0.0.1:8100/desk` for the overview page.
`export` prints where it wrote the merged file (`<run_dir>/export/all_wide.csv`; `run_dir` is set in
`fanout.toml`).

The 16 simulated participants take every seat of the example. To go through the pages yourself, run
`down` and `up` again without `bots.py`, and open eight browser tabs with a different label in each:
`http://127.0.0.1:8100/join?participant_label=p1`, `...=p2`, up to `p8`. The tabs go to the two
conditions in turn, and each condition needs four players to form a group. Without different
labels, tabs of one browser count as the same participant. The oTree admin pages ask for the user
`admin` and the `admin_password` written in `<run_dir>/state.json`.

## Run a real study on a server

> **Warning: `up` erases the databases it is pointed at.** It runs `otree resetdb` on every database
> in the config each time. If a database already has a participant who opened a page, `up` stops and
> says so (use `revive` to go on with the same data). `up my_study.toml --fresh` starts over anyway,
> after copying those databases to `<run_dir>/backup/before_up_<time>/`. Still, export and copy the
> data of the previous run before starting a new one. The config cannot be changed in the middle of a study.

1. **Get a server.** A fresh Ubuntu 22.04 or 24.04 machine with a fixed public IP address, with
   ports 80 and 443 open in the provider's firewall. Plan one CPU core per oTree server, plus a few spare.
2. **Install.** Log in to the server, download this repository and run the setup script once,
   giving the number of oTree servers you want (it needs `sudo`). It installs PostgreSQL, the web server Caddy and
   oTree, creates one empty database per oTree server, and stores a random database password in
   `~/fanout/db.env`.
   ```
   git clone https://github.com/akrgt/otree-fanout.git
   cd otree-fanout
   bash deploy/setup_ubuntu.sh 7
   ```
3. **Copy your oTree project to the server.** It needs one session config per condition (see
   [Preparing your project](#preparing-your-project)).
4. **Write the config file.** Create a text file in the repository folder, for example
   `my_study.toml`, following [Config](#config-toml): where your project is, the public address, and
   one `[[instance]]` block per oTree server. In the steps below, `<run_dir>` and `<public_url>`
   stand for the values you wrote there.
5. **Start.** Run these in the repository folder.
   ```
   source ~/fanout/db.env        # database password
   ulimit -n 65536               # allow many simultaneous connections (see Things to know)
   ~/fanout/venv/bin/python fanout.py up my_study.toml
   sudo cp <run_dir>/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
   ```
   The servers keep running after you log out. Then start the watcher, which restarts an oTree
   server that dies (it keeps running in the background; `down` stops it):
   ```
   nohup ~/fanout/venv/bin/python fanout.py watch my_study.toml > watch.out 2>&1 &
   ```
6. **Check before recruiting.** Open `<public_url>/desk` (user `admin`; the password is
   `admin_password` in `<run_dir>/state.json`). Go through the study yourself, including
   closing a window and opening the link again. Each test participant needs a separate browser
   profile or device (windows of one browser share cookies, so they cannot be on two oTree servers
   at once), and each condition needs a full group to get past its wait pages. Then run `down` and `up` once
   more to start from empty databases. Each `up` creates a new admin password.
7. **Recruit.** Hand out the link printed by `up`. Watch `/desk`.
8. **Finish.** Export, copy `<run_dir>/export/all_wide.csv` off the server, and only then stop.
   ```
   ~/fanout/venv/bin/python fanout.py export my_study.toml
   ~/fanout/venv/bin/python fanout.py down my_study.toml
   ```

## How participants are assigned

**One link for everyone (default).** Everyone gets `<entrance>/join`. New arrivals are assigned in
rotation over the servers in the order of the config: with conditions A, B, C the first arrival goes
to A, the second to B, the third to C, the fourth to A, and so on. Conditions therefore fill evenly
over time. A full server is skipped. When every seat is taken, later visitors are told the study is full.

A seat is taken at the moment a person opens the link, and it is not given back if that person
leaves without finishing. Set `participants` somewhat above the number of completed responses you need.

If your recruitment platform can add an ID to the link, use `<entrance>/join?participant_label=<ID>`.
A participant who opens the link again with the same ID returns to the same oTree server and the
same participant record. Without an ID, the tool issues one and stores it in a browser cookie, so
returning only works in the same browser.

**Personal links (you decide the condition).** If you hand out one link per participant and want to
fix each person's condition in advance, describe the labels in the config:

```toml
room = "room{k}"            # one room per oTree server: room1, room2, ...
labels = "x{k}{n:04d}"      # x10001, x10002, ... : {k} = server number, {n:04d} = running number, four digits
labels_per_instance = 3000  # how many labels to prepare per server
```

The links then look like `<entrance>/room/room1?participant_label=x10001`. The label decides the
server. Labels that are not on the list, and visits without a label, are refused. You may prepare
more labels than there are seats (`participants`); seats are taken in order of arrival.

## Config (TOML)

```toml
project = "~/my_otree_project"       # your oTree project (the folder with settings.py)
run_dir = "~/fanout/run"             # working folder; the tool copies your project here (not inside Dropbox etc.)
otree = "~/fanout/venv/bin/otree"    # the otree command to use
host = "127.0.0.1"
desk_port = 8100                     # internal port of the front desk and overview
base_port = 8101                     # internal ports of the oTree servers: 8101, 8102, ...
room = "main"
database_url = "postgresql://fanout:${FANOUT_DB_PASSWORD}@localhost/fanout_{k}"
        # {k} is replaced by the server number (1, 2, ...); ${FANOUT_DB_PASSWORD} is read from the environment.
        # deploy/setup_ubuntu.sh creates these databases and the password.
public_url = "https://203.0.113.10"  # the address participants use; leave out when trying things locally
content_language = "ja"   # optional: oTree's pages state no language, so kanji may be drawn with Chinese glyphs;
                          # the entrance then sends "Content-Language: ja" (checked in Chrome)

[[instance]]                         # one block per oTree server
session_config = "condition_a"       # name of a session config in your settings.py
participants = 240                   # number of seats (a multiple of your group size)
# cpu = 3                            # run this server on these cores (Linux only; [2, 3] for several).
                                     # Without it the operating system spreads the servers over the cores.

[[instance]]
session_config = "condition_b"
participants = 240

[messages]                           # optional: text shown to participants by the entrance (default English)
full = "This study has reached its number of participants."
invalid = "This link cannot be used. Please open the link you were given, exactly as it is."
reopen = "Please open the link you were given again. You will continue from where you left off."
down = "The server is restarting. Please keep this page open; it will continue by itself in a few seconds."
```

`public_url` may be a domain name or a bare IP address. With an IP address, Caddy (version 2.10 or
later; the setup script installs it) requests a free certificate for the address from Let's Encrypt,
so participants get `https://` without your buying a domain. A domain name looks more trustworthy
to participants; use one if you have it.

## Preparing your project

Your app code (pages, models, templates) is used as it is. A few things to check:

- **One session config per condition.** Each oTree server runs one session config. If you now assign
  treatments at random inside a single session config, that still works, but all of it then runs on
  one server. To spread the load, define one session config per condition.
- **`id_in_session` starts at 1 on every server.** Use `participant.code` or the label, together with
  the column `fanout_instance`, to identify people in the merged data.
- **Your project folder is not modified.** `up` copies it into `run_dir` and appends a few lines to
  the copy's `settings.py` (database address, rooms, and the debug setting, so that participants
  never see oTree's debug panel). In the copy it also removes blank lines in front of
  `{% extends %}` at the top of a template, which would make oTree render the page twice.

## Data

`export` downloads oTree's "all apps (wide)" CSV from every server and stacks them into one file,
adding the columns `fanout_instance` (server number) and `fanout_session_config`. As in oTree's own
export, there is one row per seat, including seats nobody used; `participant.visited` tells them
apart. It also writes the long form, one file per app, `long_<app>.csv`: one row per participant and
round (the shape of oTree's per-app export), with the participant. and session. columns, `round_number`,
and that app's player., group. and subsession. columns; participants of servers that do not run the app
are left out. The same files can be downloaded from the overview page (`/desk`, "Download the data of all
servers (zip, wide and long)", i.e. `/desk/export.zip`: one CSV per server, `all_wide.csv` and the
`long_<app>.csv` files; it always asks for
the admin password and serves one download at a time). During a study, the participants of a server
wait while its data is read: with seven servers of 300 seats (2,100 rows, 300 simulated participants
under way on one of them) a download took 1.4 to 1.7 seconds and a light request to the busy server
waited up to 1.0 second; with seven servers of 24 seats it took 0.3 seconds and no extra wait was
visible. Other exports
(page times, custom exports, chat logs) are not merged; download them from each server's admin
pages, which you reach from `/desk`.


### Copies of the data during the study

`backup` copies every server's database as it is, without going through oTree (`pg_dump` for
PostgreSQL, SQLite's own backup call for SQLite). Nothing inside oTree is held up, so no participant
waits for it. The copies go to `<run_dir>/backup/<date_time>/` and stay on this machine. Old copies
are never removed, so watch the free space yourself (with less than 2 GB free no copy is made, and
that is reported).

```sh
python fanout.py backup my_study.toml      # one copy, now
```

With an interval in the config, `watch` keeps copying. If no participant has done anything since
the last copy, no copy is made (an idle study does not pile up identical copies; the next one is
made when a participant does something). Each copy adds one line to
`<run_dir>/backup.log`; a failure is reported once in the watcher's log (and to `notify`).

```toml
[backup]
every = 300          # seconds; without it nothing is copied automatically
# only if pg_dump is not on PATH; put it before the first [[instance]]:
# pg_dump = "/usr/lib/postgresql/16/bin/pg_dump"
```

To restore, create an empty database and run `pg_restore --no-owner -d <database> inst1.pgc`; to get
CSV files, point oTree at the restored database and export. In one test (7 conditions x 300 seats,
300 simulated participants playing in one of them) the seven copies took 0.6 s and about 1.3 MB in
total, with no visible increase in the wait of light requests. In the same test the oTree process
used at most 128 MB around the exports that do go through oTree (`export` and the zip).

## Study design and a pre-registration draft (optional)

A hand-written config works as before. To lay out the design on a page instead, run `python design.py fanout.toml`
and open http://127.0.0.1:8300/ (on that machine only).

- It reads the oTree project of the config ("project") as text and lists the session configs and the fields of each
  app's Player. The apps are not run.
- Enter factors and levels, and a table of conditions (session config, values handed to it, levels, seats, planned
  N). "Make one condition per combination" fills the table with every combination.
- "Save to the config" writes the conditions back as `[[instance]]` and keeps the design in `[design]`; every other
  setting stays. The earlier file is moved into `_trash_YYYYMMDD/` next to it (its comments are not carried over).
- "Write the pre-registration draft" writes, into `prereg/`, the answers to AsPredicted's questions with the parts
  that follow from the design filled in (conditions, sample size, dependent variables, title), plus a copy of the
  design and its SHA-256. The questions follow AsPredicted version 2.00 (eleven questions, as of December 2026);
  the multiple-choice ones (data collected, type of study, data source) are chosen on the page. With `[dashboard] language = "ja"`, the questions and choices
  also show a Japanese rendering. It is a draft
  until it is registered.
- The values handed to the session config and the planned N are kept in the config, but `up` does not hand them
  to oTree yet.

## How it works

**Why one oTree server uses one core.** oTree processes page loads and live updates (the websocket
messages behind wait pages and live pages) strictly one after another inside one Python process.
Starting several processes for the same session does not help group tasks: the "everyone has
arrived" signal of a wait page only reaches participants connected to the same process.

**Why separate servers work.** A group never spans two servers, so wait pages and grouping by
arrival time behave within each server as they do in an ordinary oTree. Several servers run at the
same time, so several cores are used.

**How a participant reaches the right server.** On the first visit, the front desk (a small program
in this repository) picks a server, remembers the choice, and sets a browser cookie. From then on
the web server in front (Caddy) reads the cookie and passes that participant's traffic straight to
their oTree server. The participant sees one address from start to finish.

![The front desk sets a cookie on the first visit; afterwards the entrance routes by that cookie](docs/routing.png)

## Things to know

- **Splitting one condition over several servers has a cost.** Grouping by arrival time
  (`group_by_arrival_time`) only matches people on the same server. More servers per condition means
  longer waits for a group and more people left without one. Start with one server per condition.
- **`ulimit -n 65536`.** Linux limits how many connections a program may hold open (1,024 by
  default), and every participant holds at least one. Run this in the same terminal just before `up`.
- **Page timeouts need PostgreSQL.** With SQLite (oTree's default file database), automatic
  submissions on `timeout_seconds` fail when many happen at once.
- **"Finished" on the overview** counts everyone who reached the last page, including people moved
  there by timeouts. Count completions for your analysis from the data.
- **If an oTree server dies.** Its participants see a "restarting" notice until it is back; other servers go
  on. `fanout.py revive` restarts whatever no longer answers, on the same database, so participants
  continue where they were after reloading the page. `fanout.py watch` does this automatically
  within seconds (see [Keeping servers alive](#keeping-servers-alive)). PostgreSQL only. After a
  reboot of the machine nothing starts by itself: log in and run `revive`, then `watch`. Never use
  `up` for this; it erases the data.
- **Use a separate browser profile for admin pages.** Opening a server's admin pages from `/desk`
  switches that browser to that server. Do not play a test participant in the same browser profile.
- **Cookies last 24 hours.** The cookies that remember a participant's server expire after one day.
  For a study in which people come back later than that, hand out links with an ID or personal
  links, and tell participants to return through the same link.
- **Old run folders are kept.** Each `up` renames the previous `run_dir` to `<run_dir>_old_<time>`
  (logs, exports and the password file of that run). The PostgreSQL databases are not kept: they are
  erased (with `--fresh`, after a copy; without it, `up` refuses a database that has participants).
- **Keep `state.json` private.** It holds the admin password and oTree's REST key.
- **The admin password changes with every `up`.** To keep one password, set `admin_password = "${FANOUT_ADMIN_PASSWORD}"` in the config and define that environment variable before `up` (at least 8 characters; do not write the password itself into a file you share).
- If `settings.py` sets `DATABASE_URL` itself, the copy overrides it with the configured value, and
  `up` checks where each server is really connected before erasing anything.
- **Ubuntu's automatic updates may restart the database during a study.** When unattended-upgrades updates a
  library that PostgreSQL uses, it restarts PostgreSQL (for less than a second). Each oTree server then fails its
  first request once and connects again; participants' pages reconnect by themselves, and the download of all
  data tries once more. During a study, turn the automatic updates off or keep them from restarting services,
  and turn them back on afterwards.

## Overview page

`/desk` shows everything on one page and refreshes every ten seconds. The top row has the totals
(started, active, on a wait page, no request for 90 seconds, reached the last page), how many oTree
servers answer, the machine's load, whether `watch` is running and how often it restarted
something, and the free disk space. Below it is one card per oTree server with its head counts, the
pages participants are on (with round numbers), and a link to that server's admin pages. A server
that does not answer gets a red border.

At the bottom, "Load" (Linux only) shows, every five seconds, the CPU and memory of each oTree server, of the
database and of the front desk, and how long one small request to each oTree server takes, with the highest value of
the last five minutes. One oTree server can use about one core only, so one near 100% or one that answers slowly is
crowded; its row turns red. "Each core" shows the use of every core; its bar turns yellow from 60% and red from 80%. The top row also shows the CPU and memory of the whole machine.

Each oTree server's admin pages also get a "Report" tab that shows this overview, so you can move
between one server and the whole study. The tab is added to the copy of the project, in the first
app of the session config, unless that app already has an `admin_report.html`.

Optional settings:

```toml
[dashboard]
title = "My study"
language = "ja"              # "en" (default) or "ja"
timezone = "Asia/Tokyo"      # for the clock on the page; default is the machine's time zone
target = 240                 # recruiting target per server: a progress bar, and a note when it is reached

[dashboard.count]            # extra head counts from participant.vars: true, or equal to a value
"Dropped out" = "dropped_out"
"No group formed" = "cancellation_reason=initial_matching_timeout"

[dashboard.columns]          # extra columns on the per-participant page: title = participant.vars key
"Dropped in round" = "dropped_round"
```

### One row per participant

Each card links to `/desk/inst/<k>` ("each participant"), the page of one oTree server. It has one
row per participant who has started: label, state (active, wait page, no request, last page), app,
page, round, group, time on the current page, time since the last request, and how far through the
pages they are. Marks from `[dashboard.count]` and the columns of `[dashboard.columns]` are added.
Above it is one row per group, with the rounds and pages its members are on and the longest time any
of them has gone without a request. The rows can be ordered by attention needed (default), label,
progress, or group. The page refreshes every ten seconds and only reads the database; it works with
any oTree app and needs no settings. Above the groups is one row per app, with the people in it.

The group is the group of the app and round the participant is in now, read from oTree's own
tables. It is left empty while a participant waits to be grouped by arrival time, and in an app
whose round has one group for everyone. Seats that have not been started are counted, not listed.

`up` copies `[dashboard]` and `[messages]` into the run. To change them while a study is running,
edit the config and restart the front desk only:

```sh
python fanout.py desk my_study.toml
```

The oTree servers are not touched. In one test, 120 test participants arrived at three per second
through Caddy 2.11.9 while the front desk was restarted twice; a probe of the entrance every 0.1
second got an answer all 400 times, and all 120 got in. Without a proxy in front, someone who
arrives in that instant (well under a second) can get a connection error.

### New sessions without restarting

"Create new sessions" on the overview (`/desk/sessions`, always behind the admin password) lists every
oTree server with its config, its session, its seats, and how many people are still in progress.
Tick the servers, enter the number of seats for each, and press the button: each ticked server gets
a new session of its own config, in its room, through oTree's REST API. The room links stay the same
and now lead to the new sessions, so the links already handed out keep working. Nothing is
restarted and nothing is deleted.

- The overview, the per-participant pages and the seat count of the front desk follow the new
  session. The old session and its data stay in the database; the export keeps every session that
  fanout created (`fanout_other_session` = 0) and marks only sessions created elsewhere, e.g. on
  oTree's admin pages.
- A server where people are still in progress is skipped unless "create even where people are
  still in progress" is ticked. Those people can finish in the old session, but anyone who opens the
  room link again starts over in the new one.
- oTree refuses a number of seats that does not fit its groups (usually a multiple of the group
  size); the page shows oTree's message.
- Each new session is written to `<run_dir>/sessions.log`. The watcher also writes a line to
  `watch.log` when a room starts to lead to a session that fanout did not create (one created again
  or deleted on oTree's admin pages), so you can tell when it happened.

### Participant links per condition

With `labels` in the config, "Participant links" on the overview (`/desk/links`, always behind the
admin password) takes a number of links for each condition and downloads a CSV with one link per
person: `<public address>/room/<that condition's room>?participant_label=<label>`. The label decides
the condition.

- Labels are taken in the order of the label list, skipping any that were handed out or used in the
  current sessions, so no label is handed out twice. After "Create new sessions" or "Empty the
  databases", the same links are used again and the page starts again from the first label.
- If a condition has too few unused labels left, no links are made at all and the page says how many
  are left.
- Each list is kept as `<run_dir>/links/links_<time>.csv` and can be downloaded again from the page;
  `<run_dir>/links.log` has one line per list with the count and the label range of each condition.
- fanout does not know about links made and handed out outside it. Put their labels in the table
  `issued` of `desk.sqlite3` and the page skips them.

### Empty the databases

"Empty the databases" on the overview (`/desk/reset`, always behind the admin password) does what
`fanout.py reset <config>` does: it stops every oTree server, empties its database and starts it
again with a new session of the same config, seats and room, so the links handed out work again
from the start.

- As with `down` and `up --fresh`, the old run folder is moved aside and every database that has
  participants is copied first (`<run_dir>/backup/before_up_<time>/`). Nothing is deleted.
- Unlike them, the watcher keeps running and the admin password and the REST key stay the same.
- The links page starts again from the first label, since the same links are used again; the lists
  made before are kept and can still be downloaded.
- A word has to be typed in the box first ("empty" on the English page). If people are on a page
  (active or on a wait page), nothing happens unless the box below is ticked.
- If the config cannot be read (an environment variable missing, for example), nothing is stopped.
- The page that follows moves to the overview by itself when the reset is done; the log is
  `<run_dir>_reset.log`, outside the run folder.
- The page works on runs whose config path is known (set by `up` or `desk`).

## Keeping servers alive

`watch` checks every oTree server and the front desk every three seconds. When one does not answer,
it stops what is left of it and starts it again on the same database, without copying or resetting
anything, and writes a line to `<run_dir>/watch.log`. A server that dies five times within ten
minutes (a full disk, a stopped database) is reported once and from then on tried again only once a
minute, so that it comes back by itself when the cause is gone. To be told at once,
set `notify = "your-command"` in the config; the message is passed to it as the last argument.

In one test with 168 simulated participants in seven conditions, oTree servers were killed 15 times
(one every 45 seconds, at all stages of the study) and the front desk twice. Each was answering
again within four seconds of being killed; every participant who reloaded the page continued, all
groups finished or ended as the app intends, and the data had no inconsistencies.

While a server is down, the entrance (Caddy) holds each request for up to ten seconds and passes it
on as soon as the server answers again, so a restart of a few seconds looks like a slow page and
forms sent during it are not lost. If the server is still down after ten seconds, the participant
sees a short notice (the `down` text under `[messages]`) that opens the same page again every five
seconds. Limits: a request that the server was already working on when it died still fails; the
participant then sees the notice and continues from the current page (in a repeat of the test above,
25 of about 11,000 requests, against 56 without the holding; both numbers are from Caddy 2.10.2, which,
as described below, also fails the POSTs sent during the outage). A page timeout that falls due while
the server is down is not submitted by oTree afterwards.

**Mind the Caddy version.** Holding a form submission (POST) that arrives while the server is down
was verified with Caddy 2.11.9. With Caddy 2.10.2, GET requests were held and delivered, but every
POST sent during the outage failed with 502 the moment the server was back (log: `ContentLength=29
with Body length 0`); the participant then sees the notice, the same page opens again, and the input
has to be entered again. The measurement: GET and POST requests are sent through the entrance every 0.25 seconds while
oTree is killed and revived (three to five seconds). With 2.11.9 every POST sent during the outage
was delivered, over http (HTTP/1.1) and over https (`tls internal`, HTTP/2); over http the one
request sent at the instant of the kill failed in some runs. HTTP/3 was not measured.

In a test with eight real browsers (four on each of two oTree servers) playing ten rounds while
oTree was killed eight times, all eight finished without reloading or re-entering anything with
2.11.9. At the moments of the kills the browsers were on a timed task (twice all four), the grouping
wait page (once, one browser), the results wait page (once, one browser) and the contribution page
(twice, one browser each). With 2.10.2 only one finished (the simulated participants do not enter a
value twice). Which version fixed this was not looked up.

### Coming back by itself after a reboot

The only command to run at boot is `watch` (never `up`: it resets the database). `watch` starts
whatever does not answer on the same database.

`python fanout.py unit my_study.toml` writes a unit that watches that config, to
`<run_dir>_fanout-watch.service`, and prints the three commands that put it in /etc (they need sudo,
so you run them). When you move from a test config to the real one, run it again instead of editing
the config name inside the unit by hand. `up` says so when a unit watches another config. `db.env` is
read if it sits next to the `otree` virtualenv (`~/fanout/db.env`); otherwise set `env_file = "..."`
in the config. The result has the same form as this unit:

```ini
[Unit]
Description=otree-fanout watcher (revives the oTree servers and the front desk)
After=network-online.target postgresql.service
Wants=postgresql.service

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/fanout/tool
# db.env holds the values used as ${...} in the config (database address, admin_password)
ExecStart=/bin/bash -c 'set -a; . /home/ubuntu/fanout/db.env; set +a; exec /home/ubuntu/fanout/venv/bin/python fanout.py watch my_study.toml'
LimitNOFILE=65536
Restart=always
RestartSec=5
# stopping the watcher must not stop the oTree servers it started
KillMode=process

[Install]
WantedBy=multi-user.target
```

In one test, with 168 simulated participants under way, the watcher, all seven oTree servers, the
front desk and Caddy were killed and the database was stopped and started; then the `ExecStart` line
above was run. Everything answered again after four seconds, all 168 finished, and the data had no
inconsistencies. The settings of the unit above (`KillMode=process`, `Restart=always`) were checked with a
transient systemd unit: restarting or stopping the unit left the oTree servers running as the same
processes, killing the watcher brought back only the watcher after 5 s, and a killed oTree server was
revived by it. While a watcher started by hand is still running, the unit's watcher exits ("already
running") and is restarted every 5 s; once the manual one is stopped, the next restart takes over.
`down` leaves a mark, so a watcher that is restarted automatically starts nothing until `up` or
`revive` is run (you can run `down` and then `up` while the unit stays active). The watcher also keeps
its hands off while `up` or `revive` is starting the servers. To bring back what `down` stopped, with
the same data, use `revive`. The mark exists since the version of 2026-11-27: if a run that was
stopped by an older `down` is still there, run `down` once more with the new version before enabling
the unit, or the watcher will start that old run again. A reboot of the machine itself was not tested. `down` and `revive` stop a process
only if both its recorded number and its command line match, so numbers that belong to other
programs after a reboot are left alone.

## Load test

In one test, seven conditions with 320 participants each (a four-player, ten-round public goods
game) ran on one 16-vCPU cloud server over HTTPS: 2,232 simulated participants arriving within one
minute and playing at human speed, plus a few real browsers. None of about 159,000 requests failed.
One oTree server used at most about three quarters of one core.

![Response times in the load test: median 0.10 s, 95th percentile 0.55 s, 99th percentile 1.03 s, slowest 2.43 s](docs/response_time.png)

This is one app on one machine, with simulated participants sent from a single location. It has
not yet been repeated with human participants. Test your own study before recruiting: `bots.py`
simulates participants over the network (without opening browsers) for the bundled example, and is
a starting point for writing the same for your pages.

## Files

| File | Purpose |
|---|---|
| `fanout.py` | the commands `up`, `status`, `export`, `down`, `revive`, `watch`, `backup`, `desk` |
| `desk.py` | the front desk (assigns participants to servers), the overview page and the per-participant pages |
| `deploy/setup_ubuntu.sh` | one-time server setup |
| `fanout.toml` | example config for the bundled example |
| `example_project/` | a small public goods game for trying things out |
| `bots.py`, `check_example.py` | simulated participants and a data check for the example |

## License and citation

MIT License. otree-fanout does not include oTree. If you use oTree in research, please cite it:

Chen, D. L., Schonger, M., & Wickens, C. (2016). oTree—An open-source platform for laboratory, online, and field experiments. *Journal of Behavioral and Experimental Finance*, 9, 88–97.

Author: Akira Goto
