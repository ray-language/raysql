#!/usr/bin/env bash
# The differential test, end to end: ./raysql on a free port, a PostgreSQL 18 of its own in Docker
# (locale C, so text sorts by bytes as in raysql) on a port Docker picks, the fixed cases in
# tests/sql and N generated ones. The container runs in the foreground of its `docker run --rm`,
# whose PID this script holds: signalling that PID stops PostgreSQL and removes the container.
#
# usage: scripts/difftest.sh [GENERATED_CASES] [FIRST_SEED]
set -u
cases=${1:-200}
seed=${2:-1}
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
name="raysql-difftest-$$"
docker run --rm --name "$name" -e POSTGRES_PASSWORD=oracle -e POSTGRES_USER=probe -e POSTGRES_DB=probe \
  -e POSTGRES_INITDB_ARGS="--locale=C --encoding=UTF8" -p 127.0.0.1::5432 postgres:18-alpine > "$work/pg.log" 2>&1 &
dpid=$!
printf '[server]\nlisten = "127.0.0.1:0"\ndata = "%s/data"\nauth = "trust"\n' "$work" > "$work/raysql.toml"
"$here/raysql" serve --config "$work/raysql.toml" > "$work/out" 2> "$work/err" &
pid=$!
for _ in $(seq 1 100); do grep -q listening "$work/out" 2>/dev/null && break; sleep 0.1; done
rport=$(sed -n 's/.*127.0.0.1:\([0-9]*\).*/\1/p' "$work/out" | head -1)
pgport=""
for _ in $(seq 1 120); do
  pgport=$(docker port "$name" 5432 2>/dev/null | head -1 | sed 's/.*://')
  if [ -n "$pgport" ] && PGPASSWORD=oracle psql "host=127.0.0.1 port=$pgport user=probe dbname=probe" -X -q -c "select 1" > /dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
python3 "$here/scripts/difftest.py" --pg "$pgport" --raysql "$rport" --fuzz "$cases" --seed "$seed" "$here"/tests/sql/*.sql
status=$?
[ -n "$pid" ] && kill "$pid"
[ -n "$dpid" ] && kill "$dpid"
wait 2>/dev/null
rm -rf "$work"
exit $status
