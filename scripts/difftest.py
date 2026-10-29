#!/usr/bin/env python3
"""Differential test: the same SQL through psql against raysql and against a real PostgreSQL.

    scripts/difftest.py --pg PORT --raysql PORT FILE.sql...      fixed cases
    scripts/difftest.py --pg PORT --raysql PORT --fuzz N [--seed S]

Both servers must accept user `probe`, database `probe` (PGPASSWORD for PostgreSQL). Every
statement is echoed (-e), errors print as their SQLSTATE (VERBOSITY=sqlstate), and the two outputs
are compared statement by statement: cells that are numbers on both sides compare as numbers
(PostgreSQL prints numeric with trailing zeros, raysql has no numeric type), everything else
exactly. A mismatch prints both sides of that statement.
"""

import argparse
import os
import random
import subprocess
import sys
import tempfile


def run_psql(port, path, password):
    env = dict(os.environ)
    if password:
        env["PGPASSWORD"] = password
    out = subprocess.run(
        ["psql", f"host=127.0.0.1 port={port} user=probe dbname=probe sslmode=disable",
         "-X", "-q", "-A", "-F", "|", "-P", "null=NULL", "-P", "footer=off",
         "-v", "VERBOSITY=sqlstate", "-v", "ON_ERROR_STOP=0", "-e", "-f", path],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, timeout=600)
    return out.stdout


def blocks(text, statements):
    """Splits psql -e output into one block per statement (the echo lines start each block)."""
    lines = text.splitlines()
    out = []
    cur = None
    starts = set(s.splitlines()[0] for s in statements)
    for line in lines:
        if line in starts:
            cur = [line]
            out.append(cur)
        elif cur is not None:
            # psql prints errors as "psql:FILE:LINE: ERROR:  CODE": the location differs per run
            if line.startswith("psql:") and ": ERROR:" in line:
                line = "ERROR: " + line.split("ERROR:", 1)[1].strip()
            if line.startswith("psql:") and (": NOTICE:" in line or ": WARNING:" in line):
                continue
            cur.append(line)
    return out


def as_number(s):
    try:
        return float(s)
    except ValueError:
        return None


def same_cell(a, b):
    if a == b:
        return True
    x, y = as_number(a), as_number(b)
    if x is None or y is None:
        return False
    if x == y:
        return True
    return abs(x - y) <= 1e-9 * max(abs(x), abs(y))


def same_block(a, b):
    if len(a) != len(b):
        return False
    for la, lb in zip(a, b):
        ca, cb = la.split("|"), lb.split("|")
        if len(ca) != len(cb) or not all(same_cell(p, q) for p, q in zip(ca, cb)):
            return False
    return True


def split_statements(sql):
    """One statement per line: the cases this script runs are written that way."""
    out = []
    for l in sql.splitlines():
        l = l.strip()
        if l and not l.startswith("--"):
            out.append(l if l.endswith(";") else l + ";")
    return out


def compare(sql, args, label):
    statements = split_statements(sql)
    with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as f:
        f.write("\n".join(statements) + "\n")
        path = f.name
    try:
        pg = blocks(run_psql(args.pg, path, args.pg_password), statements)
        rs = blocks(run_psql(args.raysql, path, ""), statements)
    finally:
        os.unlink(path)
    bad = 0
    for i, (a, b) in enumerate(zip(pg, rs)):
        if not same_block(a, b):
            bad += 1
            if bad <= args.show:
                print(f"--- {label}: statement {i + 1}: {a[0]}")
                print("  postgres: " + "\n            ".join(a[1:]))
                print("  raysql:   " + "\n            ".join(b[1:]))
    if len(pg) != len(rs):
        bad += 1
        print(f"--- {label}: postgres ran {len(pg)} statement(s), raysql {len(rs)}")
    return len(statements), bad


# ---- the generator

class Gen:
    def __init__(self, rnd):
        self.r = rnd

    def pick(self, xs):
        return self.r.choice(xs)

    def chance(self, p):
        return self.r.random() < p

    def int_lit(self):
        return str(self.r.randint(-5, 20))

    def text_lit(self):
        return "'" + self.pick(["a", "b", "ab", "ba", "abc", "x", "", "A", "zz", "a%", "_b"]) + "'"

    def int_expr(self, cols, d=0):
        ints = [c for c, t in cols if t == "int"]
        texts = [c for c, t in cols if t == "text"]
        if d > 2 or self.chance(0.35):
            return self.pick(ints) if ints and self.chance(0.7) else self.int_lit()
        k = self.r.randint(0, 8)
        a, b = self.int_expr(cols, d + 1), self.int_expr(cols, d + 1)
        if k == 0:
            return f"({a} + {b})"
        if k == 1:
            return f"({a} - {b})"
        if k == 2:
            return f"({a} * {self.int_lit()})"
        if k == 3:
            return f"({a} / {self.pick(['2', '3', '-4', f'nullif({b}, 0)'])})"
        if k == 4:
            return f"({a} % {self.pick(['2', '5', '-3', f'nullif({b}, 0)'])})"
        if k == 5:
            return f"abs({a})"
        if k == 6:
            return f"coalesce({a}, {b})"
        if k == 7 and texts:
            return f"length({self.text_expr(cols, d + 1)})"
        return f"(case when {self.bool_expr(cols, d + 1)} then {a} else {b} end)"

    def text_expr(self, cols, d=0):
        texts = [c for c, t in cols if t == "text"]
        if d > 2 or self.chance(0.4):
            return self.pick(texts) if texts and self.chance(0.7) else self.text_lit()
        k = self.r.randint(0, 9)
        a, b = self.text_expr(cols, d + 1), self.text_expr(cols, d + 1)
        if k == 6:
            return f"lower({a})"
        if k == 7:
            return f"replace({a}, {self.text_lit()}, {self.text_lit()})"
        if k == 8:
            return f"trim({a})"
        if k == 9:
            return f"nullif({a}, {b})"
        if k == 0:
            return f"({a} || {b})"
        if k == 1:
            return f"upper({a})"
        if k == 2:
            return f"substr({a}, {self.r.randint(0, 3)}, {self.r.randint(0, 3)})"
        if k == 3:
            return f"coalesce({a}, {b})"
        if k == 4:
            return f"cast({self.int_expr(cols, d + 1)} as text)"
        return f"(case when {self.bool_expr(cols, d + 1)} then {a} end)"

    def float_expr(self, cols, d=0):
        if d > 2 or self.chance(0.4):
            return self.pick(["t1.d", "t1.d", "0.5", "2.25", "-1.5"]) if ("t1.d", "float") in cols else self.pick(["0.5", "2.25"])
        a, b = self.float_expr(cols, d + 1), self.float_expr(cols, d + 1)
        return self.pick([f"({a} + {b})", f"({a} - {b})", f"({a} * {b})", f"abs({a})", "round(t1.d)" if ("t1.d", "float") in cols else "2.0",
                          f"({a} * {self.int_expr(cols, d + 1)})", f"coalesce({a}, {b})", f"floor({a})"])

    def bool_expr(self, cols, d=0):
        k = self.r.randint(0, 9 if d < 2 else 4)
        if k == 0:
            return f"{self.int_expr(cols, d + 1)} {self.pick(['=', '<', '>', '<=', '>=', '<>'])} {self.int_expr(cols, d + 1)}"
        if k == 1:
            return f"{self.text_expr(cols, d + 1)} {self.pick(['=', '<', '>', '<>'])} {self.text_expr(cols, d + 1)}"
        if k == 2:
            return f"{self.int_expr(cols, d + 1)} is {self.pick(['', 'not '])}null"
        if k == 3:
            return f"{self.text_expr(cols, d + 1)} {self.pick(['like', 'not like'])} {self.pick([chr(39) + p + chr(39) for p in ['a%', '%b', '_', '%', 'a_c', '']])}"
        if k == 4:
            return f"{self.int_expr(cols, d + 1)} {self.pick(['in', 'not in'])} ({', '.join(self.pick([self.int_lit(), 'null']) for _ in range(self.r.randint(1, 6)))})"
        if k == 5:
            return f"({self.bool_expr(cols, d + 1)} and {self.bool_expr(cols, d + 1)})"
        if k == 6:
            return f"({self.bool_expr(cols, d + 1)} or {self.bool_expr(cols, d + 1)})"
        if k == 7:
            return f"not ({self.bool_expr(cols, d + 1)})"
        if k == 8:
            return f"{self.int_expr(cols, d + 1)} between {self.int_lit()} and {self.int_lit()}"
        if k == 9 and self.chance(0.5):
            return f"{self.int_expr(cols, d + 1)} {self.pick(['in', 'not in'])} (select x from t2 where {self.bool_expr(self.T2, d + 2)})"
        return f"{self.pick(['exists', 'not exists'])} (select 1 from t2 where t2.x = {self.int_expr(cols, d + 1)})"

    def setup(self):
        out = ["drop table if exists t1", "drop table if exists t2",
               "create table t1 (id bigint primary key, a bigint, b bigint, c text, e boolean, d float8)",
               "create table t2 (id bigint primary key, t1_id bigint, x bigint, y text)"]
        rows = []
        for i in range(1, self.r.randint(5, 25)):
            vals = [str(i)] + [self.pick([self.int_lit(), self.int_lit(), "null"]) for _ in range(2)]
            vals.append(self.pick([self.text_lit(), self.text_lit(), "null"]))
            vals.append(self.pick(["true", "false", "null"]))
            vals.append(self.pick(["0.5", "-2.25", "1e3", "null", "3"]))
            rows.append("(" + ", ".join(vals) + ")")
        out.append("insert into t1 values " + ", ".join(rows))
        rows = []
        for i in range(1, self.r.randint(3, 20)):
            rows.append(f"({i}, {self.pick([str(self.r.randint(1, 25)), 'null'])}, {self.pick([self.int_lit(), 'null'])}, {self.pick([self.text_lit(), 'null'])})")
        out.append("insert into t2 values " + ", ".join(rows))
        return out

    T1 = [("t1.id", "int"), ("t1.a", "int"), ("t1.b", "int"), ("t1.c", "text"), ("t1.d", "float")]
    T2 = [("t2.id", "int"), ("t2.t1_id", "int"), ("t2.x", "int"), ("t2.y", "text")]

    def query(self):
        k = self.r.randint(0, 9)
        if k <= 3:
            cols = self.T1
            n = self.r.randint(1, 4)
            items = [self.pick([self.int_expr, self.text_expr, self.float_expr])(cols) for _ in range(n)]
            sel = ", ".join(f"{e} as c{i}" for i, e in enumerate(items))
            where = f" where {self.bool_expr(cols)}" if self.chance(0.7) else ""
            order = ", ".join(str(i + 1) + self.pick(["", " desc", " desc nulls last", " nulls first"]) for i in range(n))
            distinct = "distinct " if self.chance(0.2) else ""
            limit = f" limit {self.r.randint(0, 5)}" if self.chance(0.2) else ""
            if self.chance(0.15):
                limit += f" offset {self.r.randint(0, 4)}"
            return f"select {distinct}{sel} from t1{where} order by {order}{limit}"
        if k <= 5:
            cols = self.T1 + self.T2
            kind = self.pick(["join", "left join"])
            on = self.pick(["t2.t1_id = t1.id", "t2.x = t1.a", f"t2.x = t1.a and {self.bool_expr(cols)}"])
            items = [self.pick([self.int_expr, self.text_expr])(cols) for _ in range(self.r.randint(1, 3))]
            sel = ", ".join(f"{e} as c{i}" for i, e in enumerate(items))
            where = f" where {self.bool_expr(cols)}" if self.chance(0.5) else ""
            return f"select t1.id, t2.id, {sel} from t1 {kind} t2 on {on}{where} order by 1, 2, {', '.join(str(i + 3) for i in range(len(items)))}"
        if k <= 7:
            cols = self.T1
            g = self.pick(["a", "b", "c", "e", "a % 3", "coalesce(c, 'none')", "a, c"])
            aggs = [self.pick(["count(*)", "count(b)", "sum(a)", "min(c)", "max(b)", "count(distinct c)",
                               f"sum({self.int_expr(cols)})", "min(a + b)", "avg(a)", "sum(d)", "max(d)", "count(d)", "string_agg(c, ',' order by c)" if False else "max(c)"])
                    for _ in range(self.r.randint(1, 3))]
            having = self.pick(["", "", f" having count(*) > {self.r.randint(0, 2)}", f" having sum(a) > {self.int_lit()}", " having max(c) is not null"])
            where = f" where {self.bool_expr(cols)}" if self.chance(0.4) else ""
            ng = len(g.split(","))
            return f"select {g}, {', '.join(aggs)} from t1{where} group by {g}{having} order by {', '.join(str(i + 1) for i in range(ng))}"
        if k == 8:
            return f"select id, (select count(*) from t2 where t2.t1_id = t1.id), (select max(x) from t2 where t2.y = t1.c) from t1 where {self.bool_expr(self.T1)} order by 1"
        op = self.pick(["union", "union all", "except", "intersect"])
        return f"select a from t1 where {self.bool_expr(self.T1)} {op} select x from t2 where {self.bool_expr(self.T2)} order by 1"

    def dml(self):
        k = self.r.randint(0, 2)
        if k == 0:
            return [f"update t1 set b = {self.int_expr(self.T1)}, c = {self.text_expr(self.T1)} where {self.bool_expr(self.T1)}",
                    "select * from t1 order by id"]
        if k == 1:
            return [f"delete from t2 where {self.bool_expr(self.T2)}", "select * from t2 order by id"]
        return [f"insert into t1 select id + 100, b, a, c, e from t1 where {self.bool_expr(self.T1)}",
                "select * from t1 order by id"]

    def case(self, n):
        out = self.setup()
        for _ in range(n):
            if self.chance(0.15):
                out.extend(self.dml())
            else:
                out.append(self.query())
        return "\n".join(out) + "\n"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--pg", required=True)
    p.add_argument("--pg-password", default=os.environ.get("PGPASSWORD", "oracle"))
    p.add_argument("--raysql", required=True)
    p.add_argument("--fuzz", type=int, default=0)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--queries", type=int, default=40)
    p.add_argument("--show", type=int, default=5)
    p.add_argument("files", nargs="*")
    args = p.parse_args()
    total = bad = 0
    for path in args.files:
        n, b = compare(open(path).read(), args, path)
        total += n
        bad += b
    for i in range(args.fuzz):
        seed = args.seed + i
        n, b = compare(Gen(random.Random(seed)).case(args.queries), args, f"seed {seed}")
        total += n
        bad += b
    print(f"{total} statement(s), {bad} mismatch(es)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
