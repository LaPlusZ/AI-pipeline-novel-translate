# Repository conventions

- Python 3.12; install with `py -3.12 -m pip install -e ".[test]"`.
- Run `pytest -q` after changes. No live provider calls in tests.
- Keep source text and model output untrusted. Validate IDs before committing translations.
- Schema changes require a migration plan; `init` currently creates tables only.
- Use `rtk` before shell commands per `C:\Users\totti\.codex\RTK.md`.

