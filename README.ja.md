# otree-fanout

oTree 本体を変えずに，独立した oTree を何個も並べて，1つの実験として動かすための道具です．

[English](README.md)

oTree は1つのプロセスが要求を1件ずつ順番に処理します．そのため，組で進める実験（公共財ゲームなど）に数百人が同時に来ると，サーバーの CPU が余っていても待ち時間が伸びます．otree-fanout は条件ごと（または条件の中で何個かに分けて）別々の oTree を立て，入口・一覧・書き出しだけを1つにまとめます．組は必ず同じ oTree の中で作られるので，アプリのコードは変えずに済みます．

![1つの入口の後ろに，データベースを別々に持つ独立した oTree が並ぶ](docs/architecture.png)

- oTree 6.0 系（6.0.14 で確認），Python 3.11 以上，PostgreSQL が前提です
- oTree 本体には手を入れません．プロジェクトも書き換えません（`up` は写しを作り，写しの `settings.py` の末尾に数行を足すだけです）

## 仕組み

**1つの oTree では足りない理由**　oTree は，画面の要求もソケットの通信も，1つのプロセスの中の1つの鍵で順番に処理します．そのため，サーバーに何コアあっても，1つの oTree が使うのは1コアです．同じセッションを複数のプロセスで動かす方法は，組の課題では使えません．待機ページの「全員そろった」という知らせが，同じプロセスにいる参加者にしか届かないためです．

**otree-fanout のやり方**　条件ごとに別々の oTree と別々のデータベースを用意します．組が2つの oTree にまたがることはないので，待機ページも到着順の組づくりも，1つの oTree のときと同じように動きます．7条件なら，1コアではなく7コアを使えます．

**参加者が正しい oTree に届くまで**　全員が同じアドレスを開きます．最初の訪問で，入口の受付が oTree を決め（順番に，またはラベルが指す先に），その割り当てを覚えて cookie を付けます．以後は外向けの入口が cookie を見て，その参加者の要求とソケットを同じ oTree へ直接流します．開き直した人は同じ席に戻ります．

![最初の訪問で受付が cookie を付け，以後は入口がその cookie で振り分ける](docs/routing.png)

**プロジェクトの扱い**　`up` はプロジェクトを実行用フォルダに写し，写しから oTree を起動します．写しの `settings.py` の末尾に数行（データベースの接続先・部屋・デバッグの設定）を足すだけで，元のプロジェクトには触りません．

## 入っているもの

| ファイル | 役割 |
|---|---|
| `fanout.py` | `up`（起動）・`status`（人数）・`export`（書き出しの結合）・`down`（停止） |
| `desk.py` | 入口（参加者を各 oTree へ振り分ける）と，全体の人数の一覧ページ |
| `deploy/setup_ubuntu.sh` | Ubuntu のサーバーの準備（PostgreSQL・Caddy・oTree を入れた仮想環境） |
| `example_project/` | 試験用の小さな公共財ゲーム（説明→到着順に4人組→3ラウンド） |
| `bots.py`・`check_example.py` | 負荷試験用の参加者役（ブラウザを使わない）と書き出しの点検．`example_project` 用 |
| `fanout.toml` | 設定の例 |

## 使い方

```
python fanout.py up     fanout.toml   # oTree を N 個と入口を起動し，各 oTree にセッションを作る
python fanout.py status fanout.toml   # 人数の内訳
python fanout.py export fanout.toml   # 全 oTree の書き出しを1つの CSV に結合
python fanout.py down   fanout.toml   # 全部止める
```

参加者に配る URL は1つだけです（`<入口>/join`）．入口は並べた順に1人ずつ oTree へ回し，同じ人が開き直したら同じ oTree の同じ席へ戻します．募集サイトが ID を渡せるなら `?participant_label=<ID>` を付け，渡せないなら入口が番号を発行して cookie で覚えます．

結合した書き出しには，`fanout_instance` と `fanout_session_config` の2列が加わります．

## 設定（TOML）

```toml
project = "example_project"          # oTree のプロジェクト
run_dir = "~/otree_run/fanout_run"   # 実行用フォルダ（Dropbox などの同期フォルダの外に置く）
otree = "otree"                      # otree コマンド（仮想環境の中のものを絶対パスで指すのが安全）
host = "127.0.0.1"
desk_port = 8100                     # 入口と一覧
base_port = 8101                     # oTree は 8101, 8102, …
room = "main"
database_url = "postgresql://USER:${FANOUT_DB_PASSWORD}@localhost/fanout_{k}"   # {k} は oTree の番号．データベースは先に作っておく
public_url = "https://exp.example.org"                                          # 外向けに出すときだけ書く

[[instance]]                         # 並べた順に1人ずつ回す
session_config = "condition_a"
participants = 240

[[instance]]
session_config = "condition_b"
participants = 240

[messages]                           # 入口が参加者に出す文言（省くと英語）
full = "募集人数に達しました"
invalid = "この URL では参加できません．配られた URL をそのまま開いてください．"
reopen = "配られた URL を開き直してください．続きから再開できます．"
```

## 個別 URL で配るとき（ラベルで条件を決める）

募集する側で参加者ごとの URL を配り，どの条件に入るかも決めておく場合は，設定にラベルの決まりを書きます．

```toml
room = "room{k}"            # oTree ごとの部屋：room1, room2, …
labels = "x{k}{n:04d}"      # ラベル：x10001, x10002, …（{k} は oTree の番号，{n} は通し番号）
labels_per_instance = 3000  # oTree 1個あたりに発行するラベルの数
```

配る URL は `<入口>/room/room1?participant_label=x10001` の形です．入口はラベルを見てその oTree へ回し，一覧にないラベルとラベルなしは断ります．同じラベルで開き直すと同じ席に戻ります．発行したラベルの数が `participants`（席の数）より多いときは，先に来た人から席が埋まり，埋まった後に来た人には満員の文言が出ます．

## 外向けに出すとき

`public_url` を書くと，`up` が [Caddy](https://caddyserver.com/) 用の `run_dir/Caddyfile` を作ります．入口が参加者に cookie（`fanout_inst=k`）を付け，Caddy がそれを見て該当の oTree へ流すので，参加者から見える URL は最後まで1つです．

- ドメイン名は無くても構いません．`public_url = "https://<IP アドレス>"` と書くと，Caddy（2.10 以降・公式の配布元のもの）が Let's Encrypt の短期の証明書を IP アドレスに対して取ります．固定の IP アドレスであることと，80番・443番が開いていることが条件です
- 一覧（`/desk`）はパスワードを求めます（利用者名 `admin`，パスワードは `run_dir/state.json` の `admin_password`）．一覧の番号を押すと，その oTree の管理画面に移ります
- `deploy/setup_ubuntu.sh N` で，新しい Ubuntu のサーバーに oTree N 個分の準備ができます

## 知っておくこと

- `up` は各 oTree のデータベースを初期化します（`otree resetdb`）．`database_url` には専用の空のデータベースを指定し，実験のデータがサーバーにしか無いあいだは `up` をやり直さないでください．`settings.py` が `DATABASE_URL` を直書きしていても，写しの末尾で設定の値に戻し，初期化の前に接続先を確かめます
- 起動の前に，開けるファイル数の上限を広げてください（`ulimit -n 65536`）．初期値の 1,024 では，1個の oTree に数百人が入ると足りなくなります
- 時間切れ（`timeout_seconds`）を使う実験は PostgreSQL が必須です．SQLite では時間切れの自動送信がデータベースのロックで失敗します
- 到着順の組づくり（`group_by_arrival_time`）は，同じ oTree に来た人どうしで組みます．1つの条件を多くの oTree に割りすぎると，組ができるまでの待ちが伸び，組めずに余る人も増えます．まず1条件＝1個で負荷を測り，足りないときだけ割ってください
- `settings.py` が `DEBUG = True` を直書きしていても，写しの側で環境変数（`OTREE_PRODUCTION`）に従う形へ戻します．直書きのままだと参加者の画面にデバッグ欄が出ます
- Caddy から oTree への接続は使い回しません（`keepalive off`）．oTree は使っていない接続を5秒で閉じるので，使い回すとまれに 502 になります
- 一覧の「Finished」は最後のページに着いた人数です．時間切れで自動的に進んだ人も入るので，分析に使う完走の数はデータから数えてください
- `state.json` には管理画面のパスワードと REST の鍵が入ります（持ち主だけが読める権限にしてあります）

## 負荷試験

ある試験では，7条件・各320人を16コアのサーバー1台で https 越しに動かしました．参加者役2,232体が1分以内に入り，人と同じ速さで進め，本物のブラウザも混ぜています．約15万9千件の要求で失敗は0件，応答時間の中央値は0.10秒，最も遅い要求で2.4秒でした．oTree 1個は最大で1コアの4分の3ほどを使いました．数字はアプリによって変わるので，募集の前に自分の実験で試してください．

![負荷試験の応答時間：中央値0.10秒，95％点0.55秒，99％点1.03秒，最大2.43秒](docs/response_time.png)

`bots.py` には追加のパッケージが要ります（`pip install httpx websockets`）．`example_project` 用です．自分のアプリには，そのページの流れに合わせた参加者役が要ります．`bots.py` はその出発点になります（oTree の待機ページをソケットで待つ方法が入っています）．

## ライセンスと引用

MIT ライセンスです．oTree 本体は含みません．oTree を使った研究では oTree の引用をお願いします：

Chen, D. L., Schonger, M., & Wickens, C. (2016). oTree—An open-source platform for laboratory, online, and field experiments. *Journal of Behavioral and Experimental Finance*, 9, 88–97.

作者：Akira Goto
