#!/usr/bin/env bash
# What N rows cost in ./raysql: loading them (multi-row INSERTs of 1000, each a synced commit),
# the resident memory, a few whole-table queries, and the time to come back up from the log and
# from a snapshot.
#
# usage: scripts/bench.sh [ROWS]
set -u
rows=${1:-1000000}
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
pid=""
config() {
  printf '[server]\nlisten = "127.0.0.1:0"\ndata = "%s/data"\nauth = "trust"\ncheckpoint_mb = %s\n' "$work" "$1" > "$work/raysql.toml"
}
up() {
  "$here/raysql" serve --config "$work/raysql.toml" > "$work/out" 2> "$work/err" &
  pid=$!
  local t0
  t0=$(python3 -c 'import time; print(time.time())')
  for _ in $(seq 1 3000); do grep -q listening "$work/out" 2>/dev/null && break; sleep 0.02; done
  up_s=$(python3 -c "import time; print(round(time.time() - $t0, 2))")
  port=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' "$work/out" | head -1)
  conn="host=127.0.0.1 port=$port user=bench dbname=bench sslmode=disable"
}
down() {
  [ -n "$pid" ] && kill "$pid"
  wait "$pid" 2>/dev/null
  pid=""
}
timed() {
  local label=$1
  shift
  local t0 t1 out
  t0=$(python3 -c 'import time; print(time.time())')
  out=$(psql "$conn" -X -q -At -v ON_ERROR_STOP=1 "$@" 2>&1)
  t1=$(python3 -c 'import time; print(time.time())')
  printf "  %-46s %8s s   %s\n" "$label" "$(python3 -c "print(round($t1 - $t0, 3))")" "$(echo "$out" | head -1 | cut -c1-40)"
}
rss() { ps -o rss= -p "$pid" | awk '{printf "%.0f MiB", $1 / 1024}'; }

config 0
up
psql "$conn" -X -q -c "create table items (id bigint primary key, grp int not null, name text, price float8)" \
  -c "create table groups (id int primary key, label text)"
python3 - "$rows" > "$work/load.sql" <<'PY'
import sys
n = int(sys.argv[1])
print("insert into groups values " + ", ".join(f"({g}, 'group {g}')" for g in range(100)) + ";")
for start in range(0, n, 1000):
    vals = ", ".join(f"({i}, {i % 100}, 'item number {i}', {(i * 37) % 1000 / 10})" for i in range(start, min(start + 1000, n)))
    print(f"insert into items values {vals};")
PY
echo "raysql $(./raysql version 2>/dev/null | cut -d' ' -f2), $rows rows"
timed "load ($((rows / 1000)) INSERTs of 1000 rows)" -f "$work/load.sql"
echo "  resident memory after loading: $(rss)"
timed "count(*)" -c "select count(*) from items"
timed "point lookup by primary key" -c "select name from items where id = $((rows / 2))"
timed "GROUP BY 100 groups, 3 aggregates" -c "select grp, count(*), sum(price), max(name) from items group by grp order by grp limit 1"
timed "hash join with 100 groups" -c "select count(*) from items i join groups g on g.id = i.grp where g.label like '%7'"
timed "ORDER BY price LIMIT 10" -c "select id from items order by price desc, id limit 10"
timed "UPDATE 10% of the rows" -c "update items set price = price + 1 where grp < 10"
timed "DELETE 10% of the rows" -c "delete from items where grp >= 90"
down
log=$(ls -la "$work/data" | awk '/wal-/ {print $5}')
up
echo "  restart replaying the log ($((log / 1048576)) MiB): ${up_s} s, $(rss)"
down
# a checkpoint at the next commit: the restart after it reads the snapshot
config 1
up
psql "$conn" -X -q -c "insert into groups values (1000, 'x')"
sleep 1
down
config 0
up
snap=$(ls -la "$work/data" | awk '/snap-/ {print $5}')
echo "  restart from the snapshot ($((snap / 1048576)) MiB): ${up_s} s, $(rss)"
timed "count(*) after the restart" -c "select count(*) from items"
down
grep -v '^$' "$work/err" | head -5
rm -rf "$work"
