# Small-flavor concurrent deployment runs

Live OpenStack experiments; nothing here runs in CI. Results and limits: `docs/research/concurrent-deploy-results.md`.

- `small.py`: one batch size per stage, stops on the first failed VM (stages `stage4`, `stage10`, `stage20`, `main5`).
- `rounds.py`: many rounds, both paths adjacent in alternating order, failures recorded and the run continues.
- `cold.py` + `cold_guest.py`: every repetition rebuilds what it deploys (layer, golden, Docker Hub layers, docker pull).
- `collect.py`: ledger -> `results/` (CSV per VM, summary, ledger hashes). Offline.
- `test_*.py`: offline tests with fake clouds.

The runners are kept byte-identical to what was executed, including operator-local paths (`~/code/supplement-20261215`).
