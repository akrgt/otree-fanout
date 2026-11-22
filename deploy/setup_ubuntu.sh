#!/usr/bin/env bash
# Prepare a dedicated server for otree-fanout (Ubuntu 22.04 / 24.04; run once as a user who can sudo)
#   bash deploy/setup_ubuntu.sh 7        # 7 = number of oTree servers to run side by side
# Installs PostgreSQL, Caddy and a Python virtualenv, and creates N empty databases.
# The database password is random and is written only to ~/fanout/db.env (readable by the owner). It is never printed.
set -euo pipefail
N="${1:?give the number of oTree servers (e.g. 7)}"
BASE="$HOME/fanout"
mkdir -p "$BASE"

# Caddy from its official repository (Ubuntu's own package is too old to get certificates for an IP address)
sudo apt-get update
sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
sudo apt-get update
sudo apt-get install -y postgresql python3-venv python3-pip caddy sysstat

# --- Databases: role "fanout" and empty databases fanout_1 ... fanout_N ---
if [ ! -f "$BASE/db.env" ]; then
  PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  ( umask 077; printf 'export FANOUT_DB_PASSWORD=%s\n' "$PW" > "$BASE/db.env" )
  sudo -u postgres psql -v ON_ERROR_STOP=1 -q -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='fanout') THEN CREATE ROLE fanout LOGIN; END IF; END \$\$;"
  sudo -u postgres psql -v ON_ERROR_STOP=1 -q -c "ALTER ROLE fanout PASSWORD '$PW';" >/dev/null
  unset PW
fi
for k in $(seq 1 "$N"); do
  sudo -u postgres psql -Atc "select 1 from pg_database where datname='fanout_$k'" | grep -q 1 \
    || sudo -u postgres createdb -O fanout "fanout_$k"
done

# --- Python: oTree itself is installed unmodified, at a pinned version ---
python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install --upgrade 'pip>=26.1'
"$BASE/venv/bin/pip" install 'otree==6.0.14' 'psycopg2-binary==2.9.10'

cat <<MSG

Ready.
  databases : fanout_1 ... fanout_$N  (role fanout, localhost:5432)
  password  : $BASE/db.env  (source it; do not print it)
  otree     : $BASE/venv/bin/otree

In the config (TOML) write:
  otree = "$BASE/venv/bin/otree"
  database_url = "postgresql://fanout:\${FANOUT_DB_PASSWORD}@localhost/fanout_{k}"

Start:
  source $BASE/db.env
  ulimit -n 65536
  $BASE/venv/bin/python fanout.py up <config file>
When serving participants from outside (public_url in the config):
  sudo cp <run_dir>/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
MSG
