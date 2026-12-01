default: check

fmt:
    alejandra -q .

fmt-check:
    alejandra -q --check .

# Validate kingdom cases, decision cases, and decision_bench unit tests.
lint:
    DOMINION_ENGINE="${DOMINION_ENGINE:-$DOMINION_ENGINE_PINNED}" python3 -I scripts/bench.py check
    python3 -I scripts/decision_bench.py check
    python3 -I -m unittest discover -s tests

check: fmt-check lint

list:
    python3 -I scripts/bench.py list

render case:
    DOMINION_ENGINE="${DOMINION_ENGINE:-$DOMINION_ENGINE_PINNED}" python3 -I scripts/bench.py render {{case}}

# just sandbox [--agents PATH] [--rev REV] DIR CASE...
sandbox +args:
    DOMINION_ENGINE="${DOMINION_ENGINE:-$DOMINION_ENGINE_PINNED}" python3 -I scripts/bench.py sandbox {{args}}

# Decision-point counterfactual benchmark helpers
decisions +args:
    python3 -I scripts/decision_bench.py {{args}}
