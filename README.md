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

For fully local translation, run `ollama pull translategemma:4b`, then set `CLOUD_BASE_URL=http://localhost:11434/v1/`, `CLOUD_API_KEY=ollama`, and `CLOUD_MODEL=translategemma:4b`. The app sends TranslateGemma one source paragraph at a time using its recommended English-to-Thai prompt, assigns paragraph IDs in Python, and validates each reply. `--cloud-only` then means translation only; it skips the separate entity and summary steps. If a prior attempt failed, run `novel-translator resume --book-id <ID> --cloud-only`. Review literary nuance and names manually: deterministic checks catch copied English and missing paragraphs, not subtle mistranslations. The installed `qwen3:4b` variant may force lengthy thinking and copy English instead of translating.

## Reproduce

```powershell
novel-translator init
novel-translator import data/input/sample.txt
novel-translator status --book-id 1
novel-translator translate --book-id 1 --start 1 --end 2 --cloud-only
novel-translator export --book-id 1 --combined
.\.venv\Scripts\python.exe -m pytest -q --basetemp .pytest_tmp
node --test tests/reader_worker.test.mjs tests/scene_js.test.mjs tests/reader_js_p1.test.mjs
```

Import an EPUB by replacing the input path. The `import` command prints the book ID. For Ollama enrichment, omit `--cloud-only`. Run `novel-translator resume --book-id 1` after a failed translation. If the failed job used cloud-only mode, pass `--cloud-only` to resume as well. `export --allow-incomplete` skips unfinished chapters.

## Web novel episodes

To download public chapters from [shadowslave.space](https://shadowslave.space/chapters/1/), run `novel-translator scrape --start 3 --end 5`. This saves `chapter_0003.txt` through `chapter_0005.txt` in `data/input/shadow_slave/` and skips existing files without overwriting them. The command waits one second between page requests. Then run `novel-translator import data/input/shadow_slave` and translate the new chapter range with book ID 3. Review the site's access terms before downloading large ranges.

Put one episode in each UTF-8 TXT file inside a folder named for the series:

```text
data/input/my_web_novel/
├── chapter_0001.txt
├── chapter_0002.txt
└── chapter_0003.txt
```

Separate paragraphs with blank lines. Each file may begin with a matching `Chapter 1` marker, or contain only chapter prose. Files must have consecutive chapter numbers; unexpected files and gaps raise an error. The folder name becomes the book title. Import the **folder**, not each file:

```powershell
novel-translator import data/input/my_web_novel
novel-translator translate --book-id 1 --start 1 --end 3 --cloud-only
novel-translator export --book-id 1
```

Use the book ID printed by import. To add an episode later, create `chapter_0004.txt`, import the same folder again, then translate `--start 4 --end 4`. Existing chapters and their translations keep their IDs. Editing or removing an imported episode is rejected; use a new series folder or an explicit migration for revisions. A series previously imported as a single file remains a separate book when imported from a folder.

## Character name consistency

Cloud-only translation now discovers names and fictional terminology from source paragraphs using
the configured provider before translating an unfinished chapter. Candidates require valid paragraph
IDs, exact source evidence and a Thai spelling. New entries appear as **รออนุมัติ** in the local
editor's **ชื่อตัวละครและศัพท์เฉพาะ** panel. Select an entry, review its Thai spelling, check
**อนุมัติ**, then save to include it in future prompts. Existing spellings, approvals, aliases and
voice notes are preserved. Distinct names such as Sunny and Sunless are separate entries. Discovery
does not add alias replacements or infer relationships. Hover over a list entry to see its source chapter.

This adds billed requests per source batch (scene-aware batches of approximately 2,500–3,000 estimated
tokens), using the same provider and model. Successful chapter scans are checkpointed, including
scans with no candidates. Resume skips them. Failed scans record reported usage, save no partial
candidate list and log a warning while translation continues. Set `entity_discovery: false` in
`config/settings.yaml` to disable automatic cloud discovery. The optional Ollama extraction path
retains its existing behavior when running without `--cloud-only`.

Discovery validation now feeds the exact failing entry, target ID and reason back to the model.
Valid proposals are retained in memory while invalid proposals are corrected or withdrawn as
unsupported. Malformed JSON also triggers feedback. `max_attempts` limits discovery to three total
requests per batch by default. Reported usage is recorded for every attempt. Exhaustion saves no
partial chapter scan and reports the chapter and failing entries. Running `discover` again skips
successful chapter checkpoints and retries the failed chapter. Transport failures remain provider
errors and are not retried by this validation loop.

To discover names in already translated chapters, or retry a failed scan, run this explicitly:

```powershell
rtk proxy .\.venv\Scripts\python.exe -m novel_translator.cli discover --book-id 3 --start 1 --end 350
```

This scans imported English text and does not retranslate chapters. Wiki lookup remains a separate
research step. Review uncertain names and common-word terms before approval. Manual approval during
an active translation job can affect its later chunks, so finish reviewing before starting the next range.

Migration plan. Back up the SQLite file before the first command with this version. Opening the
database creates the additive `entity_scans` checkpoint table through `create_all`. No existing
columns or translations change. For rollback, use the previous code and retain the table, which the
older version ignores.

For an ambiguous glossary term, select **ศัพท์เฉพาะ** in the local editor and fill in
**ใช้คำไทยนี้เมื่อ** and optionally **ยกเว้นเมื่อ**. For example, approve `Rain → เรน`
when it is a person's name, excluding weather even at the start of a sentence.
Only batches containing an approved scoped term make an additional provider request to identify
its meaning. Evidence and target IDs are validated. The resulting per-paragraph glossary is shared
by the translation prompt and validation retries. Uncertain senses remain conditional rather than
forcing a spelling. Glossary entries with empty conditions retain their existing behavior.
This also applies to paragraph suggestions and quality checks. All reported usage is recorded.
Model disambiguation needs human review and can be wrong.

Before using this version on an existing database, back up the SQLite file. Opening it adds
`glossary_rules` through `create_all`. Existing glossary rows are retained and need no backfill.
For rollback, retain the table and use the previous code. Older code ignores the meaning conditions
and treats those terms using its previous unconditional glossary behavior.

The local review editor's **ชื่อตัวละครและศัพท์เฉพาะ** panel now includes character voice notes
and up to ten conversation-partner rules. Each rule specifies who the character talks to, self/other
pronouns and/or tone, a starting chapter, and an optional ending chapter. Approve the character and
save. Notes and active rules guide future translation and paragraph suggestions, not export replacements.
Avoid overlapping contradictory rules. Rules apply only when speaker and partner are established;
the model is instructed not to guess their identity. Nearby source paragraphs also select relevant
characters, so a character mentioned just before a pronoun can provide context.
Profiles use a versioned JSON value in the existing `speech_notes` column, with legacy plain text still
readable. No schema migration is needed. Back up SQLite before editing profiles; older application
versions may show the JSON as raw speech notes if rolled back. Existing name approvals remain valid.

Approve preferred spellings before translating new episodes. Add observed misspellings as `--alias`; export will normalize only explicitly approved names and aliases:

```powershell
novel-translator name-approve --book-id 3 --name Sunny --thai ซันนี่ --alias ซันนีย์ --alias ซันนี
novel-translator name-approve --book-id 3 --name Sunless --thai ซันเลส
novel-translator export --book-id 3
```

Approved names are included in later translation prompts. This fixes name spelling, but a 4B translation model can still mistranslate meaning or produce stiff prose. Review chapters before relying on them; a style instruction alone did not reliably fix the tested errors.

## Workflow and storage

Explicit standalone scene dividers such as `* * *`, `***`, `---` and `___` now split new
chunks before token limits are applied. Dividers retain their original paragraph IDs and text
without a model request. Pending chunks imported by older versions are translated scene by
scene and still commit atomically as the original chunk. Nearby references and earlier translated
paragraph pairs stop at the scene boundary. Approved style, terminology and chapter summaries
remain available. Completed chunks are skipped. This requires no schema migration.

During translation, validation retries now retain valid paragraphs in memory and request only failed
paragraphs, with their validation errors and previous draft. The model receives the approved style,
names and context again. Invalid JSON or ambiguous IDs/order require the entire currently requested
batch again with explicit feedback. `max_attempts` includes the first attempt (default three rounds).
Every merged chunk is validated for IDs, order and required terms before translations are committed.
If repairs exhaust the limit, no partial chunk is saved; resume retries that chunk. Provider transport
failures still follow the existing provider retry behavior, not the validation-repair loop.
Usage reported for each attempt is recorded separately, including failed validation attempts. This
improves accounting but cannot capture tokens a provider never reports, such as a lost response.
These repairs apply to translate/resume/dashboard jobs; editor suggestions remain explicit single
requests. Local text validation is deferred to the caller so valid sibling paragraphs can be retained.
No schema change or reader deployment is needed.

Translation context now includes up to two earlier saved English/Thai paragraph pairs (bounded to
1,500 characters per language), plus earlier chapter summaries. Future chapters are never included.
References are trimmed to the context budget; the budget does not truncate translation targets or
approved style. In cloud-only mode, a missing chapter summary is generated after translation using
the configured translation provider, with roughly one additional billed request per chapter. Set
`continuity_summaries: false` in `config/settings.yaml` to disable these additional summary requests.
Existing summaries and earlier translations are still used. Summary failures are logged and do not
undo completed translations; rerunning the chapter range retries missing summaries. Chapters over
60,000 source characters skip cloud summarization with a warning. Token usage is recorded, including
summary responses that fail validation. No schema change is required.

`init` creates SQLite tables. Import stores ordered chapters, paragraphs, stable paragraph IDs, hashes, and chunks. Chunking targets 1,000 estimated tokens and caps at 1,200, splitting only between paragraphs. A paragraph above the cap raises an explicit error. The fallback count is roughly one token per four characters; tune `config/settings.yaml` for a model's tokenizer if needed. Optional nearby paragraphs are reference-only. Context includes approved glossary terms, relevant character profiles, and summaries from earlier chapters only. Ollama and cloud-discovery suggestions are unapproved by default; approve entries in the local review editor's **ชื่อตัวละครและศัพท์เฉพาะ** panel (or via `name-approve`) before they become mandatory.

SQLite WAL and index upgrade/rollback: back up the SQLite database before upgrading. Opening a file-based database enables SQLite WAL journal mode (`PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=30000`), records schema progress via `PRAGMA user_version`, and creates additive tables and secondary lookup indexes (`ix_chunks_status`, `ix_translation_revisions_paragraph_id`, `ix_chapter_summaries_book_id_chapter_number`, `ix_translation_jobs_book_id_status`, `ix_llm_usage_book_id`) automatically via `CREATE INDEX IF NOT EXISTS` without altering existing columns or rows. To roll back to an earlier version, stop running CLI/editor/dashboard processes cleanly (optionally run `PRAGMA wal_checkpoint(TRUNCATE); PRAGMA journal_mode=DELETE;` if switching to tooling that expects rollback-journal mode) and run the previous code; older versions safely ignore additive tables, `user_version`, and secondary indexes.

The cloud response must be JSON with `paragraphs: [{paragraph_id, text}]`. The validator checks IDs, order, nonempty translations, and approved terms. Each completed chunk's translations commit in one transaction; usage is recorded per attempt independently. `running` and `failed` chunks are retried on resume; completed chunks are skipped. Reimport of an unchanged path is idempotent, while changed source bytes raise an error. A crash after the provider bills but before SQLite commits can cause a second billed request.

`status` reports chunk counts and recorded token usage. `export` writes numbered chapter files in source order under `data/output/<book_name>/`; `--combined` also writes `complete.txt`. Incomplete chapters fail export unless explicitly skipped.

## Read translated chapters

After exporting, open the local reading UI:

```powershell
python -m novel_translator.cli read --path data/output/shadow_slave
```

The command opens `http://127.0.0.1:8765/` in your browser. Use the chapter list, previous/next buttons, or left/right arrow keys to navigate. Episode titles found in exported chapter headings appear in the list and can be searched. Click **ทำเครื่องหมายว่าอ่านจบแล้ว** at the end of an episode to mark it as read; click again to undo. The reader remembers read episodes, your last chapter, scroll position, font size, and theme in that browser. Reading progress is stored per browser and does not sync between devices. Press Ctrl+C in the terminal to stop it. If Windows blocks `novel-translator.exe`, the `python -m` command above avoids the blocked launcher. For another book, pass its folder under `data/output/` to `--path`. Re-export after translating more chapters, then refresh the reader.

The chapter list supports collapsible section headings. Set the real section ranges in `config/reader_sections.json` when they are known. For example, `{"shadow_slave": [{"title": "บทที่ 1: ชื่อบท", "start": 1, "end": 25}]}` puts episodes 1–25 under that heading; any episodes outside defined ranges appear under "ยังไม่จัดบท". Restart the reader after editing this file.

## Review and edit translations

### Reusable system messages

Open **คำแปลข้อความระบบที่ใช้ซ้ำ** in the local editor and click **โหลดรายการข้อความซ้ำ**.
The panel groups identical bracketed source paragraphs within this book, shows their saved Thai
variants and counts, and lets you approve an existing variant or enter your preferred wording.
Saving an approval does not change saved chapters. Later translate/resume/dashboard jobs reuse
the approved text for exact matches (ignoring outer whitespace), preserving each paragraph ID.
Changed numbers or wording require a separate approval. Unapprove an entry to stop future reuse.
Mixed chunks still validate and save atomically. A reused message that conflicts with current basic
glossary validation stops with an error so its approval can be updated. Human-approved exact text
takes precedence over automatic sense classification for that message. Reuse itself makes no model
request. Optional chapter summarization can still make a separate billed request.

Back up the SQLite file before the first command with this version. Opening the database adds
`approved_messages` through `create_all`, without changing existing tables or translations.
For rollback, retain the added table and use the older code, which ignores these approvals.

### Quality review queue

For a whole-scene read-through, open **อ่านเกลาสำนวนทั้งฉาก**, choose a scene, then click
**อ่านฉากและเสนอคำแก้**. Scenes follow explicit dividers, or the whole chapter when none exist.
Save all edits and finish translating every paragraph in the scene first. Each request supports a
complete scene of up to 100 paragraphs and 40,000 combined English/Thai characters. Larger scenes
are rejected explicitly so the review never silently drops part of a scene.

The first provider call reads the entire Thai scene for rhythm, repetition, dialogue, register and
cohesion. Its paragraph IDs and exact Thai quotes, including cross-paragraph evidence, are checked.
Only flagged paragraphs then go through bilingual review with nearby context from the same scene.
That pass can dismiss a concern or return a complete paragraph suggestion checked against the
usual IDs and glossary requirements. Meaning-scoped terms can add a disambiguation call.
All reported usage is recorded, including rejected model responses. A scene with no findings uses
only the first call. These model judgments remain suggestions for human review.

Click **รับข้อเสนอในช่องแก้ไข** or **ปฏิเสธข้อเสนอ** for each result. Accepted suggestions enter
the paragraph editor. Review and save them there to create revision history. If any paragraph in
the scene changes, save and rerun the scene check before accepting more suggestions. Concurrent
database edits invalidate the response. No schema change is needed for scene review.

Open **จุดที่ควรตรวจในตอนนี้** in the local editor and click **ตรวจความหมายและสำนวนของตอนนี้**.
Save pending paragraph edits first. This checks saved translations through the configured provider in
batches of up to five paragraphs (additional billed calls), using source context, character voices,
approved terms and style. A batch above 40,000 combined source/translation characters is rejected.
Findings distinguish accuracy concerns (omission, negation, numbers, speaker, pronouns, meaning) from
fluency preferences, with possible/likely confidence, exact source/translation evidence, Thai reasoning
and suggestions. Click a finding to jump to its paragraph and use the existing editor/revision tools.
The server rejects unknown IDs and evidence that does not match the submitted paragraphs. This does
not establish that a concern is valid; human review is required, even if no concerns are found.
No translation is changed by checking. Token usage is recorded. Results stay in the current page and
clear when changing chapters or refreshing. Changed drafts are marked as potentially stale when edited
or when opening their finding; run the check again after saving. Stop takes effect after the current
billed request. Failures show partial coverage, never a complete pass; the existing results remain visible.
No schema migration or hosted-reader deployment is needed for this local editor feature.

In the local editor, open **เกลาสำนวน / แปลใหม่เฉพาะย่อหน้า** under a translated paragraph.
Choose fluency polishing, dialogue adjustment, or fresh translation, optionally add an instruction,
then click **ขอคำแนะนำจากโมเดล**. This calls the configured `CLOUD_MODEL` through `CLOUD_BASE_URL`
and incurs the provider's normal charges. It uses the English source, current editor draft, nearby
source paragraphs, approved names/terms and saved book style. Save style changes before requesting.
The preview shows before/after text, model and token usage; usage is recorded in SQLite.
Click **ใช้คำแนะนำในช่องแก้ไข**, review it, then **บันทึก** to save with the existing revision history.
Discarding the suggestion keeps the previous prose. A request never replaces a saved translation.
Only one suggestion request runs at a time in this editor. Failed validation is shown without an
automatic retry. Provider-level connection/rate-limit retries may still occur as in normal translation.
Deterministic validation checks paragraph IDs and required terms, not literary accuracy; compare
meaning with the English before saving. Re-export and deploy after accepting edits to update readers.
No schema migration is needed for this feature. It uses the existing usage and revision tables.

### Book-specific translation style

Run `python -m novel_translator.cli review --book-id 3` and open **สำนวนประจำเรื่องและตัวอย่างที่อนุมัติ**.
Enter a style guide (up to 2,000 characters), for example contemporary Thai narration, concise action,
natural dialogue, and preservation of sarcasm without added details. Add up to five English/Thai examples
(up to 1,500 characters per language per example), then click **อนุมัติและบันทึกสำนวน**.
Each paragraph also has **ใช้เป็นตัวอย่างสำนวน**, which copies the source and current editor text into
the style form for review; saving the style form approves these copies without changing the translation.
Examples are snapshots: later paragraph edits do not change them. Edit or remove them in the style panel.
Clear the guide and remove all examples, then save, to disable the custom style.

Saved style is scoped to the book and included in subsequent translation requests, including cloud-only
mode and local models. Already completed chunks are skipped as before; export does not rewrite prose.
Avoid changing the style during an active translation job, as the next chunk picks up the saved settings.
Approved style is retained when reference context is trimmed and adds input tokens; short examples keep
costs down. Source meaning, approved terms, IDs and completeness take priority over stylistic preferences.
This local editor and its style settings are not published in the shared reader. No provider call is made
when saving settings, and literary quality still needs evaluation on actual translations.

Migration: before the first command with this version, back up the SQLite file. Opening the database
adds the `book_styles` table through `create_all`; existing tables and translations are unchanged.
No backfill is needed. For rollback, use the previous code and leave this table in place; it is ignored.

To start or retry translation from a local dashboard, run:

```powershell
python -m novel_translator.cli dashboard --book-id 3
```

Open `http://127.0.0.1:8767/`, select the first and last episode, and click **เริ่มแปลช่วงนี้**. The page refreshes progress for the latest selected range every two seconds, shows failed chunks and recorded token usage, and offers **ลองงานที่ล้มเหลวอีกครั้ง** after a failed job. Keep the terminal open while translation runs. The dashboard uses the same model settings and pipeline as the CLI; its default checkbox skips optional Ollama extraction and summaries. It runs only on your computer, and its controls are not included in the hosted reader.

Open the local side-by-side editor for a translated book:

```powershell
python -m novel_translator.cli review --book-id 3
```

It opens `http://127.0.0.1:8766/`. Select an episode, compare each English paragraph with its Thai translation, edit the Thai text, and click **บันทึก** for that paragraph. Changes are saved directly in the local SQLite database; the English source stays unchanged. Untranslated paragraphs cannot be edited here. Stop the server with Ctrl+C. The editor binds to your computer only and is not included in the static site for friends.

The editor creates a timestamped SQLite backup under `data/backups/` each time `review` starts. Use **ประวัติ / ย้อนกลับ** beside a paragraph to view prior text and restore one version; restoring creates another history entry. Backups and revision text stay on your computer and are ignored by Git. After editing, run `python -m novel_translator.cli export --book-id 3` to refresh the local reading files. Run `deploy-reader` to export, check, rebuild, and publish an updated protected site when ready.

Open **ชื่อตัวละครและศัพท์เฉพาะ** in the same local editor to review suggested entries or add one. Choose an entry to change its Thai spelling, aliases (characters only), and approval state. **ดูตัวอย่าง** shows up to five paragraphs that character-name normalization would change on export. Approved glossary terms guide later translations, but do not rewrite already translated chapters. Re-export after changing an approved character name. This editor is local and is not copied into the hosted reader.

Migration plan for existing SQLite databases: the next command that opens the database creates the additive `translation_revisions` table through `Base.metadata.create_all`; existing translations remain as they are, and history starts with the first new edit. Before running `review` on an existing database for the first time, copy the SQLite database file to a safe location if you need a pre-migration snapshot. To roll back the code, retain the table and use the previous version of the application; the previous version ignores it. Do not drop the table until its history is no longer needed.

## Share the reader with selected friends

Check the exported chapters before building the site:

```powershell
python -m novel_translator.cli check-reader --book-id 3 --path data/output/shadow_slave
```

This compares the exported chapter files with the book's chapters in SQLite, flags approved character-name variants, and points out lines with at least eight English words and no Thai letters. Each finding includes a chapter and line number; the command exits with code 1 when it finds anything. English findings are prompts for human review, not proof of a bad translation. Approve known name variants and re-export to apply them; edit/retranslate genuine prose issues before publishing.

Then build a static site from the exported TXT files. This does not use SQLite, Ollama, or a translation API while friends read:

```powershell
python -m novel_translator.cli build-reader --path data/output/shadow_slave
```

The upload folder is `data/output/reader_site/`. It contains `index.html`, the reader assets, a chapter index, and **the full text of every exported chapter**. `data/output/` is ignored by Git. Rebuild after each export and upload the new folder. Do not put this folder in the public source repository.

To host it without leaving your computer on, first identify your Cloudflare project type. **Set access rules and verify them before uploading the chapter files.**

### Worker with Static Assets

If the project has an **Access** tab beside **Settings** and Settings says **Delete Worker**, use this route:

1. Create a reusable **Allow** policy under **Zero Trust → Access controls → Policies** with **Include → Emails** containing only your email and your friends' exact email addresses. Add [One-time PIN login](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/) under **Zero Trust → Integrations → Identity providers**.
2. In the Worker, choose **Access → Protect this Worker behind Access → All traffic** and select that policy. If the login page still offers only **Cloudflare** and says sign-in is restricted to account members, the restriction comes from the Cloudflare identity provider, not necessarily from a policy. Go to **Zero Trust → Access controls → Applications**, open this Worker's Access application, and add **One-time PIN** to its login methods. Keep the exact-email Allow policy attached. Only remove a separate account-member policy if one is actually listed on the application. [Worker-level Access](https://developers.cloudflare.com/workers/configuration/cloudflare-access/#protect-one-worker) protects production and preview URLs together. Verify an unlisted email cannot open the protected Worker.
3. On the Worker's **Overview** page, click **New deployment** at the top right. Upload the `data/output/reader_site/` folder as the new static assets and deploy it. The protected production link is the `*.workers.dev` address shown on Overview. Rebuild and use **New deployment** again after an export.

After confirming **All traffic** is protected by the exact-email Access policy, future updates can run as one command:

```powershell
python -m novel_translator.cli deploy-reader --book-id 3 --worker shadow-slave-thai
```

This exports all chapters, runs `check-reader`, builds the static site, verifies that the named Worker already exists, then deploys its assets with [Wrangler](https://developers.cloudflare.com/workers/wrangler/commands/workers/#deploy). It stops before deployment if export or QA fails. Install Node.js for `npx`; before the first update, sign in once with `npx wrangler@4 login`. The command does not change Access rules, so keep them enabled before running it. Exported text and the site folder remain outside Git.

To sync the last reading position and read status across devices, keep **Access → All traffic** enabled and create a [Cloudflare D1 database](https://developers.cloudflare.com/d1/get-started/) once:

```powershell
npx wrangler@4 d1 create novel-reader-progress
```

Copy the `database_id` UUID from the output. Then deploy with the D1 binding:

```powershell
python -m novel_translator.cli deploy-reader --book-id 3 --worker shadow-slave-thai --sync-database-id YOUR-DATABASE-UUID
```

The command runs all sorted additive SQL migrations under `cloudflare/migrations/` (`0001_reader_progress.sql` and `0002_reader_progress_updated_at.sql`) on that D1 database before deploying the Worker script and assets. Migration `0002_reader_progress_updated_at.sql` is idempotent and adds `reader_state_meta` (`email`, `book`, `updated_at`) without modifying existing `reader_state` or `reader_read` rows; existing rows default to `updated_at = 0` and require no backfill. To roll back, redeploy the previous Worker version and leave `reader_state_meta` in place (the older Worker ignores it). It writes generated Wrangler and migration files under ignored `data/output/`. Future deployments must include the same `--sync-database-id` to preserve the sync API and binding. The Worker reads the email identity verified by [Cloudflare Access](https://developers.cloudflare.com/workers/configuration/cloudflare-access/#read-authenticated-user-identity-with-ctxaccess) and keeps each email's progress separate. On the first visit, existing read marks (chunked for long novels) and the last position in that browser are copied to D1. Later visits load the server state and ignore stale older offline position updates. When the sync API is unavailable, the reader still uses browser storage.

### Pages Direct Upload

If you created a Pages project, follow [Cloudflare Pages Direct Upload](https://developers.cloudflare.com/pages/get-started/direct-upload/) instead:

1. Create a Pages project by uploading a temporary folder containing only a harmless placeholder `index.html` page (kept separate from `reader_site/`). Do not upload `reader_site/` yet.
2. In the Pages project, open **Settings → General → Enable access policy**. Cloudflare initially protects preview URLs only. Follow [Cloudflare's steps to protect the production `*.pages.dev` hostname too](https://developers.cloudflare.com/pages/platform/known-issues/#enable-access-on-your-pagesdev-domain): manage that Access application, remove `*` from its Public hostname Subdomain, then enable the preview policy again. Confirm both production and preview hostnames have policies.
3. In **Zero Trust → Access controls → Applications**, configure an **Allow** policy for each hostname using only the specific friends' email addresses, plus your own. Use [One-time PIN](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/) so they can sign in with a code emailed to them. Do not use an unrestricted email domain or a Bypass policy.
4. Test the production URL and a preview URL in a private browser window with an unlisted email. Both must be denied before you upload any chapters.
5. In Pages, create a **production** deployment by dragging in `data/output/reader_site/`. Send the protected production link to approved friends. After an update, rebuild and create another production deployment.

Cloudflare's default Pages access switch alone does **not** protect the production URL. Access settings live in Cloudflare, not in this repository. Confirm you have the right to share the translated text before uploading it.

## Troubleshooting and limits

- Missing cloud configuration: set both `CLOUD_API_KEY` and `CLOUD_MODEL` in `.env`.
- Ollama connection/model error: start Ollama, pull the configured model, or run cloud-only.
- Invalid JSON or paragraph IDs: inspect the failed chunk and retry with `resume`.
- A source paragraph above `max_tokens`: split it manually at a meaningful boundary and reimport under a new path.
- Schema changes currently require a manual migration or a fresh database. This MVP does not include a migration framework.
- The context estimate is approximate; long target chunks can exceed a provider's actual token budget.
- EPUB export, parallel translation workers, and vector search are future work. (A local review UI with paragraph revision suggestions, quality checks, and whole-scene literary review is included via `review`.)

Tests use original sample text and fake clients. No credentials, local model, or internet are needed for tests. Live cloud and Ollama calls have not been verified by the offline suite.
