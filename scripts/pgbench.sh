#!/usr/bin/env bash
# pgbench against ./raysql, over SCRAM-SHA-256 with a password, in the three query modes
# (simple, extended, prepared). The accounts table is loaded with plain INSERTs (raysql has no
# COPY, so `pgbench -i` does not work), then three scripts run: a point read, an update, and the
# TPC-B-like transaction (five statements, the branch row contended by every client, so
# serialization failures are expected and retried). At the end the money must add up.
#
# usage: scripts/pgbench.sh [ACCOUNTS] [SECONDS] [CLIENTS]
set -u
accounts=${1:-100000}
secs=${2:-10}
clients=${3:-8}
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
export PGPASSWORD=bench-pass
cat > "$work/raysql.toml" <<TOML
[server]
listen = "127.0.0.1:0"
data = "$work/data"

[users]
bench = "$PGPASSWORD"
TOML
"$here/raysql" serve --config "$work/raysql.toml" > "$work/out" 2> "$work/err" &
pid=$!
for _ in $(seq 1 50); do grep -q listening "$work/out" 2>/dev/null && break; sleep 0.1; done
port=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' "$work/out" | head -1)
if [ -z "$port" ]; then echo "raysql did not start"; cat "$work/err"; [ -n "$pid" ] && kill "$pid"; exit 1; fi
conn="host=127.0.0.1 port=$port user=bench dbname=bench sslmode=disable"
sql() { psql "$conn" -X -q -At -v ON_ERROR_STOP=1 "$@"; }

sql <<'SQL'
create table pgbench_branches (bid int primary key, bbalance int not null, filler text);
create table pgbench_tellers (tid int primary key, bid int not null, tbalance int not null, filler text);
create table pgbench_accounts (aid int primary key, bid int not null, abalance int not null, filler text);
create table pgbench_history (tid int, bid int, aid int, delta int);
insert into pgbench_branches values (1, 0, '');
insert into pgbench_tellers values (1, 1, 0, ''), (2, 1, 0, ''), (3, 1, 0, ''), (4, 1, 0, ''), (5, 1, 0, ''), (6, 1, 0, ''), (7, 1, 0, ''), (8, 1, 0, ''), (9, 1, 0, ''), (10, 1, 0, '');
SQL
python3 - "$accounts" > "$work/load.sql" <<'PY'
import sys
n = int(sys.argv[1])
pad = "x" * 84
for start in range(1, n + 1, 1000):
    rows = ", ".join(f"({i}, 1, 0, '{pad}')" for i in range(start, min(start + 1000, n + 1)))
    print(f"insert into pgbench_accounts values {rows};")
PY
t0=$(python3 -c 'import time; print(time.time())')
sql -f "$work/load.sql"
t1=$(python3 -c 'import time; print(time.time())')
echo "loaded $(sql -c 'select count(*) from pgbench_accounts') accounts in $(python3 -c "print(round($t1 - $t0, 2))") s"

cat > "$work/select.sql" <<SCRIPT
\set aid random(1, $accounts)
SELECT abalance FROM pgbench_accounts WHERE aid = :aid;
SCRIPT
cat > "$work/update.sql" <<SCRIPT
\set aid random(1, $accounts)
\set delta random(-5000, 5000)
UPDATE pgbench_accounts SET abalance = abalance + :delta WHERE aid = :aid;
SCRIPT
cat > "$work/tpcb.sql" <<SCRIPT
\set aid random(1, $accounts)
\set tid random(1, 10)
\set delta random(-5000, 5000)
BEGIN;
UPDATE pgbench_accounts SET abalance = abalance + :delta WHERE aid = :aid;
SELECT abalance FROM pgbench_accounts WHERE aid = :aid;
UPDATE pgbench_tellers SET tbalance = tbalance + :delta WHERE tid = :tid;
UPDATE pgbench_branches SET bbalance = bbalance + :delta WHERE bid = 1;
INSERT INTO pgbench_history (tid, bid, aid, delta) VALUES (:tid, 1, :aid, :delta);
END;
SCRIPT

run() {
  local script=$1 mode=$2 extra=${3:-}
  local out
  out=$(pgbench "$conn" -n -f "$work/$script.sql" -M "$mode" -c "$clients" -j 2 -T "$secs" $extra 2>&1)
  local tps fails lat
  tps=$(echo "$out" | sed -n 's/^tps = \([0-9.]*\).*/\1/p' | head -1)
  lat=$(echo "$out" | sed -n 's/^latency average = \(.*\)$/\1/p' | head -1)
  fails=$(echo "$out" | sed -n 's/^number of failed transactions: \(.*\)$/\1/p' | head -1)
  local retried
  retried=$(echo "$out" | sed -n 's/^number of transactions retried: \(.*\)$/\1/p' | head -1)
  printf "%-7s %-9s %10s tps   latency %-10s failed %-14s retried %s\n" "$script" "$mode" "${tps:-?}" "${lat:-?}" "${fails:-0}" "${retried:--}"
  if [ -z "$tps" ]; then echo "$out" | tail -15; fi
}
for mode in simple extended prepared; do
  run select "$mode"
  run update "$mode"
  run tpcb "$mode" "--max-tries=100"
done

# the money adds up: every committed TPC-B transaction moved the same delta on the three levels
check=$(sql -c "select (select sum(bbalance) from pgbench_branches) = (select coalesce(sum(delta), 0) from pgbench_history), (select sum(tbalance) from pgbench_tellers) = (select coalesce(sum(delta), 0) from pgbench_history), (select count(*) from pgbench_history)")
echo "branches = history, tellers = history, history rows: $check"
ls -la "$work/data" | awk 'NR > 1 {print "  " $5 "\t" $9}'
[ -n "$pid" ] && kill "$pid"
wait "$pid" 2>/dev/null
grep -v '^$' "$work/err" | head -5
rm -rf "$work"
case "$check" in t\|t\|*) exit 0 ;; *) exit 1 ;; esac
