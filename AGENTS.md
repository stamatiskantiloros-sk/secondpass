# For agents working with this repository

This repo is a tool you run, not a codebase you need to modify. To solve a problem with
it, follow `SKILL.md`. To understand how it works, read `README.md`.

If you are asked to change the tool itself:

- Standard library only; Python 3.11+.
- Engine-specific knowledge belongs in config (`config/engines.examples.toml`) or in an
  adapter class, never in `secondpass/pipeline.py` or `secondpass/supervisor.py`.
- Run `python3 -m unittest discover -s tests` before and after. The tests start real
  subprocesses of `tools/mock_engine.py`; add a failure-injection flag there when you add
  a new failure path.
