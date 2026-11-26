"""Opaque-box End-to-End (E2E) test suite for TeamInfo (DataManage).

Scope:
    Requirement-driven 4-tier E2E suite testing the public HTTP/HTML/JSON
    interface and browser behavior of TeamInfo against isolated `/tmp`
    SQLite databases and `DATA_ROOT`/`STATIC_ROOT` directories.

Execution:
    .venv/bin/python tests/e2e/run_e2e.py [-v] [-k PATTERN] [TEST_PATH...]

Safety:
    Tests never bind `127.0.0.1:8000`, never mutate `/data/TeamInfo/.local-data/`,
    `/data/TeamInfo/data/`, or `/data/TeamInfo/staticfiles/`, and clean up all
    allocated `/tmp/teaminfo-e2e-*` directories on exit.
"""
