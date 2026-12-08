<p align="center"><img src="docs/reader-mark.svg" width="62" height="62" alt="Novel Reader mark"></p>

# AI Novel Translator

Translate English web novels into Thai, review the prose paragraph by paragraph, and read the finished chapters in a browser. A local SQLite database keeps the English source, Thai drafts, approved terminology, and edit history together as a series grows.

[Quickstart](#quickstart) · [Translation settings](#translation-settings) · [Editorial workflow](#editorial-workflow) · [Private reader](#private-reader) · [Development](#development)

## Quickstart

Use Python 3.12 or later. From the repository root in Windows PowerShell, create the environment and define a shortcut for the CLI in this shell. The shortcut uses the virtual environment’s Python directly, including on machines that block the installed `novel-translator.exe` launcher.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
function novel { .\.venv\Scripts\python.exe -m novel_translator.cli @args }
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

Import the bundled [two-chapter sample](data/input/sample.txt). These steps work before you configure a model.

```powershell
novel init
novel import data/input/sample.txt
$book = 1  # Use the book ID printed by import
novel status --book-id $book
```

Set `CLOUD_API_KEY` and `CLOUD_MODEL` in `.env`. For an OpenAI-compatible service with its own endpoint, also set `CLOUD_BASE_URL`. For a fully local setup, see [Translation settings](#translation-settings).

```powershell
novel translate --book-id $book --start 1 --end 2 --cloud-only
novel export --book-id $book --combined
novel read --book-id $book
```

The sample produces `chapter_0001.txt`, `chapter_0002.txt`, and `complete.txt` in `data/output/sample/`. The reader opens at `http://127.0.0.1:8765/`. Press Ctrl+C in the terminal to stop it. Use `novel --help` or `novel translate --help` to explore other options.

## Translation settings

| Setup | Configuration |
| --- | --- |
| Hosted translation | Set the cloud key and model in `.env` and run with `--cloud-only`. The configured provider handles translation, name discovery, and chapter summaries by default. |
| Hosted translation with local assistance | Start Ollama and run `ollama pull qwen3:4b`. Omit `--cloud-only` to use Ollama for name and term extraction and summaries. Set `OLLAMA_MODEL` and `OLLAMA_HOST` to change the defaults. |
| Fully local translation | Start Ollama and run `ollama pull translategemma:4b`. Set `CLOUD_BASE_URL=http://localhost:11434/v1/`, `CLOUD_API_KEY=ollama`, and `CLOUD_MODEL=translategemma:4b`. Run with `--cloud-only` to use this endpoint without a second Ollama model. |

> [!NOTE]
> With `--cloud-only`, discovery scans unfinished chapters and summaries provide context for later chapters. Both can incur additional provider charges. Set `entity_discovery: false` or `continuity_summaries: false` to disable the corresponding step. `status` shows the input and output tokens the provider reported.

The default chunk target is 1,000 estimated tokens, with a cap of 1,200. Standalone scene dividers such as `* * *` split chunks first and limit how far nearby reference paragraphs reach. A single paragraph must fit under the cap. See the [pipeline settings](config/settings.yaml) and [environment example](.env.example).

## Import a growing series

| Source | How to prepare it |
| --- | --- |
| TXT | Use UTF-8, blank lines between paragraphs, and a heading such as `Chapter 1` for each chapter. A file without chapter headings imports as one chapter. |
| EPUB | Pass the `.epub` file to `novel import`. Chapters follow the book’s spine order. |
| Episode folder | Put consecutive files such as `chapter_0001.txt` and `chapter_0002.txt` in a folder named for the series. Import the folder as one book. |

To append an episode, add the next numbered file and import the same folder again. Existing paragraph IDs and translations are preserved. Import rejects edits to previously imported chapters. For the built-in Shadow Slave chapter downloader, see `novel scrape --help`.

If a translation stops, run `novel resume --book-id $book --cloud-only` for a cloud-only job. For a job that used local assistance, omit the flag. Completed chunks are skipped. When a paragraph fails validation, the pipeline retries the affected paragraphs where their IDs are unambiguous, then checks the whole chunk before saving it in one transaction.

## Editorial workflow

| Local tool | Command | What you can do |
| --- | --- | --- |
| Dashboard · port 8767 | `novel dashboard --book-id $book` | Start a chapter range, monitor progress and token usage, or retry a failed job. |
| Bilingual editor · port 8766 | `novel review --book-id $book` | Compare aligned English and Thai paragraphs, save edits, and restore earlier wording. Opening the editor creates a SQLite backup in `data/backups/`. |
| Reader · port 8765 | `novel read --book-id $book` | Search exported chapters, mark episodes as read, and return to your last position. The local reader remembers progress in the browser. |

**Keep names and voices consistent.** In **ชื่อตัวละครและศัพท์เฉพาะ**, approve discovered spellings, add aliases, and set pronouns or tone for conversations between characters over a chapter range. A meaning rule can require *Rain → เรน* for a person while leaving the translator free to use *ฝน* for the weather. To scan previously translated chapters for candidates, run `novel discover --book-id $book --start 1 --end 2`.

**Teach the book’s style.** Save a style guide and approved English/Thai examples in the editor. For a recurring bracketed system message, approve one Thai rendering and future jobs reuse it for exact matches in that book.

**Review a difficult passage.** Request a paragraph revision, check a chapter for accuracy and fluency, or use **อ่านเกลาสำนวนทั้งฉาก** to read the Thai across a whole scene and check flagged passages against the English. Review the suggestion in the editor and click **บันทึก** to record the edit in revision history.

Re-export after editing. Export applies approved character spellings and aliases without a model call. Use `--allow-incomplete` to export just the finished chapters, or `--combined` to also write a single reading copy.

## Private reader

Build a standalone reader when you want to share an edition. Readers only need a browser. You can group episodes under volume headings in [reader_sections.json](config/reader_sections.json).

```powershell
novel check-reader --book-id $book
novel build-reader --book-id $book
```

`check-reader` flags missing or extra chapters, empty exports, name variants, and possible untranslated text. It exits with code 1 when it finds issues. The built site in `data/output/reader_site/` contains the full exported chapters.

> [!IMPORTANT]
> Before uploading chapters, protect all reader traffic with Cloudflare Access. Test production and preview URLs with an unlisted email and confirm access is denied. Keep the editor, dashboard, SQLite database, and backups local. [Worker Access setup](https://developers.cloudflare.com/workers/configuration/cloudflare-access/#protect-one-worker) · [Pages production hostname setup](https://developers.cloudflare.com/pages/platform/known-issues/#enable-access-on-your-pagesdev-domain)

For an existing protected Worker, install Node.js with `npx`, sign in with `npx wrangler@4 login`, and run the following with your Worker’s name. This command exports, runs the checks, builds, and deploys. A Git push is separate from reader publication.

```powershell
novel deploy-reader --book-id $book --worker your-worker-name
```

For cross-device progress, create a D1 database with `npx wrangler@4 d1 create novel-reader-progress` and pass its UUID as `--sync-database-id` on every deployment. The Worker stores progress per authenticated email and book. For a static Pages deployment, upload the built folder after verifying Access.

## Development

The [CLI](src/novel_translator/cli.py) connects [ingestion](src/novel_translator/ingestion), the [translation and review pipeline](src/novel_translator/pipeline), [book memory](src/novel_translator/memory), and [export](src/novel_translator/export). The Python suite uses temporary databases and fake providers. Run it from the repository root, then run the JavaScript tests with Node.js.

```powershell
.\.venv\Scripts\python.exe -m pytest -q --basetemp .pytest_tmp
node --test tests/reader_worker.test.mjs tests/scene_js.test.mjs tests/reader_js_p1.test.mjs
```

<details>
<summary>Database upgrades and rollback</summary>

Before upgrading, stop the local services and back up SQLite (default `data/translator.db`). Opening the database enables WAL, creates missing tables, and applies versioned, additive index migrations. To roll back, stop the services and use the earlier code with the extra tables and indexes in place. Older releases may display structured voice notes as JSON and apply glossary terms without their meaning rules. See the [SQLite initialization and migrations](src/novel_translator/db/session.py).

When D1 sync is enabled, deployment applies the [reader migrations](cloudflare/migrations) in order. To roll back the Worker, redeploy the previous version and retain the additive progress tables.

</details>
