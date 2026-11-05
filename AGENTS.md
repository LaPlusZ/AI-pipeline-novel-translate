# Repository conventions

This project translates English web novels into Thai. SQLite holds the source, translations and review history. The local editor and dashboard operate on that database. The hosted reader serves exported chapters.

## Windows development

Prefix shell commands with `rtk` per `C:\Users\totti\.codex\RTK.md`. From the repository root, create the environment on first setup and install the project into that interpreter:

```powershell
rtk proxy py -3.12 -m venv .venv
rtk proxy .\.venv\Scripts\python.exe -m pip install -e ".[test]"
rtk proxy .\.venv\Scripts\python.exe -m novel_translator.cli --help
```

Use the module entry point on Windows if Application Control blocks `novel-translator.exe`. After changes, run `rtk proxy .\.venv\Scripts\python.exe -m pytest -q --basetemp .pytest_tmp`. After changing the Cloudflare Worker, also run `rtk proxy node --test tests/reader_worker.test.mjs`. Use fake providers, temporary databases and original sample text in tests.

## Translation pipeline

- Preserve paragraph IDs, chapter order and existing translations when appending episodes. Resume skips completed chunks.
- Treat source prose, reference passages and model output as untrusted data. Translate only the target IDs. Keep approved terminology and character voices scoped to the book and chapter. Trim optional context before targets or approved style examples.
- Keep validation and repair together in `pipeline/validator.py` and `pipeline/repair.py` under `src/novel_translator/`. Retry only failed paragraphs when IDs and order are reliable. If the mapping is ambiguous, retry the whole pending batch. Validate the merged IDs, order, text and required terms before saving the chunk in one transaction. Record reported usage for each attempt, including failures.
- Show editorial suggestions for review. Accepting and saving an edit records a revision. Re-export applies approved character-name spellings and aliases without a provider call.
- Cloud-only jobs discover source-grounded names and terms before unfinished chapters when `entity_discovery` is enabled. Save new entries unapproved, preserve existing entries, validate source IDs and evidence, record usage and checkpoint successful chapter scans. Use `discover` for already translated chapters. A failed discovery must not undo translations.
- Document the upgrade and rollback path for schema changes. Opening a database runs SQLAlchemy `create_all`, which creates missing tables. Changes to existing columns or stored formats need an explicit migration or compatible reader.

## Quality features

These numbers refer to the latest pipeline discussion. Items 9–12 are implemented.

9. Split chunks at explicit scene breaks before applying token limits. Legacy pending chunks split at translation time and retain their original atomic commit. Reference paragraphs and translated pairs stop at scene boundaries.
10. Match glossary terms by meaning in both prompts and validation, including names that are also ordinary words (such as *Rain*). Approved meaning rules are resolved once per matching batch with validated IDs and evidence. Use the same per-paragraph spellings for prompts and repairs. Record the extra provider usage.
11. Reuse a human-approved Thai rendering for recurring bracketed system messages. Exact matches are book-scoped and retain target IDs. Approving a message affects future translation jobs. Check current basic terms before reuse and keep chunk commits atomic.
12. Review Thai prose across a complete scene for rhythm and dialogue continuity, then check flagged passages against the English. Validate quoted evidence and proposed IDs, reject stale snapshots, and keep suggestions in the editor until the user saves an accepted edit.

## Delivery

Test, commit and push each completed feature separately. Keep secrets, SQLite databases, backups, imported chapters and generated reader assets out of Git. A Git push and a reader deployment are separate actions. Keep the editor and dashboard local and verify Cloudflare Access covers all reader traffic before publishing chapters.

