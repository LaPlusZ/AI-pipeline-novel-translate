# AI Novel Translator

A Python 3.12 CLI for translating English TXT and EPUB chapters into Thai. Cloud translation handles prose; optional local Ollama extraction suggests memory entries and summarizes completed chapters. SQLite stores source, translations, progress, and token usage.

```mermaid
flowchart LR
  A[TXT or EPUB] --> B[Parser and deterministic chunks]
  B --> C[(SQLite)]
  C --> D[Ollama suggestions]
  D --> E[Context builder]
  E --> F[Cloud translation]
  F --> G[Validate IDs and terms]
  G --> C
  C --> H[Thai TXT export]
```

## Windows setup

Install Python 3.12 and create a virtual environment from PowerShell in this repository:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
Copy-Item .env.example .env
```

Edit `.env`: set `CLOUD_API_KEY`, `CLOUD_MODEL`, and, for a compatible non-OpenAI endpoint, `CLOUD_BASE_URL`. Never commit `.env`. Install [Ollama](https://ollama.com/download) separately, then run `ollama pull qwen3:4b` and start the Ollama service. Use `--cloud-only` when Ollama is unavailable. The default host and model are in `.env.example`.

## Reproduce

```powershell
novel-translator init
novel-translator import data/input/sample.txt
novel-translator status --book-id 1
novel-translator translate --book-id 1 --start 1 --end 2 --cloud-only
novel-translator export --book-id 1 --combined
pytest -q
```

Import an EPUB by replacing the input path. The `import` command prints the book ID. For Ollama enrichment, omit `--cloud-only`. Run `novel-translator resume --book-id 1` after a failed translation. If the failed job used cloud-only mode, pass `--cloud-only` to resume as well. `export --allow-incomplete` skips unfinished chapters.

## Workflow and storage

`init` creates SQLite tables. Import stores ordered chapters, paragraphs, stable paragraph IDs, hashes, and chunks. Chunking targets 1,000 estimated tokens and caps at 1,200, splitting only between paragraphs. A paragraph above the cap raises an explicit error. The fallback count is roughly one token per four characters; tune `config/settings.yaml` for a model's tokenizer if needed. Optional nearby paragraphs are reference-only. Context includes approved glossary terms, relevant character profiles, and summaries from earlier chapters only. Ollama suggestions are unapproved by default; approve entries in SQLite or a future review interface before they become mandatory.

The cloud response must be JSON with `paragraphs: [{paragraph_id, text}]`. The validator checks IDs, order, nonempty translations, and approved terms. Each completed chunk and its usage record commit in one transaction. `running` and `failed` chunks are retried on resume; completed chunks are skipped. Reimport of an unchanged path is idempotent, while changed source bytes raise an error. A crash after the provider bills but before SQLite commits can cause a second billed request.

`status` reports chunk counts and recorded token usage. `export` writes numbered chapter files in source order under `data/output/<book_name>/`; `--combined` also writes `complete.txt`. Incomplete chapters fail export unless explicitly skipped.

## Troubleshooting and limits

- Missing cloud configuration: set both `CLOUD_API_KEY` and `CLOUD_MODEL` in `.env`.
- Ollama connection/model error: start Ollama, pull the configured model, or run cloud-only.
- Invalid JSON or paragraph IDs: inspect the failed chunk and retry with `resume`.
- A source paragraph above `max_tokens`: split it manually at a meaningful boundary and reimport under a new path.
- Schema changes currently require a manual migration or a fresh database. This MVP does not include a migration framework.
- The context estimate is approximate; long target chunks can exceed a provider's actual token budget.
- Model-based semantic and literary review, EPUB export, parallel workers, vector search, and a review UI are future work.

Tests use original sample text and fake clients. No credentials, local model, or internet are needed for tests. Live cloud and Ollama calls have not been verified by the offline suite.
