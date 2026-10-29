# raysql — common tasks. `make` (or `make help`) lists them.

.DEFAULT_GOAL := help
.PHONY: help build test test-native fmt run difftest crash pgbench bench clean

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-12s %s\n", $$1, $$2}'

build: ## The native binary, ./raysql
	rm -f raysql
	ray build --native --release -o raysql src/main.ray

test: ## Tests on the VM
	ray test

test-native: ## The same tests as native binaries
	ray test --native

fmt: ## Format the sources
	ray fmt -w src/*.ray tests/*.ray

run: build ## Serve with ./raysql.toml (copy raysql.example.toml first)
	./raysql serve

difftest: build ## The same SQL through psql against raysql and a real PostgreSQL 18 (Docker)
	scripts/difftest.sh 300

crash: build ## kill -9 mid-commit, three rounds: every confirmed transaction must survive, whole
	python3 scripts/crash.py 3

pgbench: build ## pgbench (SCRAM, simple/extended/prepared): point reads, updates, TPC-B
	scripts/pgbench.sh

bench: build ## One million rows: load, memory, whole-table queries, restart times
	scripts/bench.sh

clean: ## Remove the binary
	rm -f raysql
