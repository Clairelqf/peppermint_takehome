# Reconciliation service — convenience targets.
.PHONY: reconcile validate run selfcheck test up clean

# Build the store from the extraction cache, resolve the chains, and write out/<study>/*.json.
reconcile:
	python3 -m service.cli --reconcile

# Prove the books balance: dashboard tie-out + bank-feed audit. Exits non-zero on any imbalance.
validate:
	python3 -m service.cli --validate

# Serve the reconciliation as a queryable HTTP API on :8080.
run:
	python3 -m service.serve

# Validate out/ structure and score it against the public sample.
selfcheck:
	python3 conformance/run_conformance.py --out ./out

# Unit tests for the matching logic + public-sample assertions (stdlib unittest).
test:
	python3 -m unittest discover -s tests -v

# Optional: Postgres + app container.
up:
	docker compose up --build

clean:
	rm -rf out
