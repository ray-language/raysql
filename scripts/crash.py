#!/usr/bin/env python3
"""kill -9 check for raysql: every transaction it confirmed must be there after a restart.

    scripts/crash.py ROUNDS

Each round starts ./raysql on a data directory kept across rounds, runs writer threads that each
commit two-row transactions (an `orders` row and its `lines` row, same id) and note every COMMIT the
server confirmed, kills the server with SIGKILL in the middle, restarts it, and checks:

- every confirmed transaction is there, with its values;
- no transaction is there by halves (an order without its line or the other way round);
- the counter row that every transaction also bumps equals the number of transactions present.

The client is a minimal PostgreSQL protocol speaker (startup, trust auth, simple query): nothing
of raysql's own code is on this side.
"""

import os
import random
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Pg:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=30)
        body = struct.pack("!I", 196608) + b"user\0crash\0database\0crash\0\0"
        self.s.sendall(struct.pack("!I", len(body) + 4) + body)
        self.status = self.drain()[1]

    def recv_exact(self, n):
        out = b""
        while len(out) < n:
            chunk = self.s.recv(n - len(out))
            if not chunk:
                raise ConnectionError("closed")
            out += chunk
        return out

    def drain(self):
        """Reads until ReadyForQuery: the rows, the error (or None), the transaction status."""
        rows, error = [], None
        while True:
            kind = self.recv_exact(1)
            (n,) = struct.unpack("!I", self.recv_exact(4))
            body = self.recv_exact(n - 4)
            if kind == b"D":
                (cols,) = struct.unpack("!H", body[:2])
                pos, row = 2, []
                for _ in range(cols):
                    (ln,) = struct.unpack("!i", body[pos:pos + 4])
                    pos += 4
                    if ln < 0:
                        row.append(None)
                    else:
                        row.append(body[pos:pos + ln].decode())
                        pos += ln
                rows.append(row)
            elif kind == b"E":
                fields = dict((f[:1], f[1:].decode()) for f in body.split(b"\0") if f)
                error = (fields.get(b"C"), fields.get(b"M"))
            elif kind == b"Z":
                return rows, body.decode(), error

    def query(self, sql):
        b = sql.encode() + b"\0"
        self.s.sendall(b"Q" + struct.pack("!I", len(b) + 4) + b)
        rows, status, error = self.drain()
        return rows, error


def start(work):
    out = open(os.path.join(work, "out"), "w")
    p = subprocess.Popen([os.path.join(HERE, "raysql"), "serve", "--config", os.path.join(work, "raysql.toml")],
                         stdout=out, stderr=subprocess.STDOUT)
    for _ in range(100):
        time.sleep(0.05)
        text = open(os.path.join(work, "out")).read()
        if "listening on" in text:
            port = int(text.split("listening on 127.0.0.1:")[-1].split(",")[0])
            return p, port
    p.kill()
    raise SystemExit("raysql did not start:\n" + open(os.path.join(work, "out")).read())


def writer(port, k, stop, acked, lock):
    try:
        c = Pg(port)
    except OSError:
        return
    rnd = random.Random(k)
    i = 0
    while not stop.is_set():
        oid = k * 10_000_000 + i
        amount = rnd.randint(1, 1000)
        try:
            # one transaction: the order, its line, and the counter
            _, err = c.query(f"begin; insert into orders values ({oid}, {amount}); "
                             f"insert into lines values ({oid}, {amount * 2}); "
                             f"update counter set n = n + 1 where id = 1; commit")
        except (OSError, ConnectionError):
            return
        if err is None:
            with lock:
                acked[oid] = amount
        elif err[0] != "40001":
            print("unexpected error:", err)
            return
        i += 1


def main():
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    writers = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    work = tempfile.mkdtemp(prefix="raysql-crash")
    with open(os.path.join(work, "raysql.toml"), "w") as f:
        # a small checkpoint size: rounds cross snapshot boundaries too
        f.write(f'[server]\nlisten = "127.0.0.1:0"\ndata = "{work}/data"\nauth = "trust"\ncheckpoint_mb = 4\n')
    acked = {}
    lock = threading.Lock()
    p, port = start(work)
    c = Pg(port)
    for sql in ["create table orders (id bigint primary key, amount int not null)",
                "create table lines (order_id bigint primary key, total int not null)",
                "create table counter (id int primary key, n int not null)",
                "insert into counter values (1, 0)"]:
        _, err = c.query(sql)
        assert err is None, err
    failures = 0
    for r in range(rounds):
        stop = threading.Event()
        ts = [threading.Thread(target=writer, args=(port, k + r * 100, stop, acked, lock)) for k in range(writers)]
        for t in ts:
            t.start()
        time.sleep(random.uniform(1.5, 3.0))
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        stop.set()
        for t in ts:
            t.join()
        p, port = start(work)
        c = Pg(port)
        orders, _ = c.query("select id, amount from orders")
        lines, _ = c.query("select order_id, total from lines")
        counter, _ = c.query("select n from counter where id = 1")
        have = {int(i): int(a) for i, a in orders}
        line = {int(i): int(t) for i, t in lines}
        lost = [o for o in acked if o not in have]
        wrong = [o for o, a in acked.items() if o in have and have[o] != a]
        halves = [o for o in have if o not in line or line[o] != have[o] * 2] + [o for o in line if o not in have]
        n = int(counter[0][0])
        extra = len(have) - len(acked)
        ok = not lost and not wrong and not halves and n == len(have)
        failures += 0 if ok else 1
        notes = [l for l in open(os.path.join(work, "out")).read().splitlines() if "recovery" in l]
        print(f"round {r + 1}: {len(acked)} confirmed, {len(have)} present ({extra} written but killed before the answer), "
              f"lost {len(lost)}, changed {len(wrong)}, halves {len(halves)}, counter {n} {'ok' if n == len(have) else 'WRONG'}"
              + (f"; {notes[-1].strip()}" if notes else ""))
    os.kill(p.pid, signal.SIGTERM)
    p.wait()
    files = sorted(os.listdir(os.path.join(work, "data")))
    print("data:", " ".join(files))
    subprocess.run(["rm", "-rf", work])
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
