from pathlib import Path
from datetime import date
import json
import logging
import re
import shutil
import subprocess
import tempfile
from sqlalchemy import case, func, select
import typer

from novel_translator.config import load_settings, resolve_project_path
from novel_translator.dashboard_server import serve_dashboard
from novel_translator.db.models import Book, Chapter, Chunk
from novel_translator.db.session import session_factory
from novel_translator.export.txt_writer import export_book, safe_book_slug
from novel_translator.export.qa import check_export
from novel_translator.ingestion.shadowslave import scrape_chapters
from novel_translator.llm.clients import CloudClient, LocalClient
from novel_translator.memory.names import approve_name
from novel_translator.pipeline.orchestrator import import_book, resume_book, status_book, translate_book
from novel_translator.pipeline.discovery import discover_book
from novel_translator.reader_server import build_reader_site, serve_reader
from novel_translator.review_server import serve_review

app = typer.Typer(no_args_is_help=True)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def services(cloud_only: bool):
    settings = load_settings()
    cloud = CloudClient(settings.cloud_api_key, settings.cloud_model, settings.cloud_base_url)
    local = None if cloud_only else LocalClient(settings.ollama_host, settings.ollama_model)
    return settings, cloud, local


@app.command()
def init():
    settings = load_settings()
    session_factory(settings.database_url)
    typer.echo(f"Initialized {settings.database_url}")


@app.command("import")
def import_command(path: Path):
    settings = load_settings()
    book_id = import_book(session_factory(settings.database_url), path, settings)
    typer.echo(f"Imported book ID {book_id}")


@app.command()
def scrape(start: int = 1, end: int = 1, output: Path = Path("data/input/shadow_slave")):
    """Save Shadow Slave chapters from shadowslave.space as numbered TXT files."""
    saved, skipped = scrape_chapters(start, end, output)
    typer.echo(f"Saved {saved} chapters to {output}; skipped {skipped} existing files")


@app.command()
def translate(book_id: int = typer.Option(...), start: int = 1, end: int = 10, cloud_only: bool = False):
    settings, cloud, local = services(cloud_only)
    factory = session_factory(settings.database_url)
    completed, failed = translate_book(factory, book_id, start, end, settings, cloud, local)
    typer.echo(f"Chunks completed: {completed}; failed: {failed}")
    typer.echo(str(status_book(factory, book_id)))


@app.command()
def resume(book_id: int = typer.Option(...), cloud_only: bool = False):
    settings, cloud, local = services(cloud_only)
    completed, failed = resume_book(session_factory(settings.database_url), book_id, settings, cloud, local)
    typer.echo(f"Chunks completed: {completed}; failed: {failed}")


@app.command()
def discover(book_id: int = typer.Option(...), start: int = 1, end: int = 10):
    """Find source-supported names and terms for approval, including already translated chapters."""
    settings, cloud, _ = services(True)
    try:
        added, skipped = discover_book(session_factory(settings.database_url), book_id, start, end, cloud, settings.max_attempts)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(f"New entries awaiting approval: {added}; chapters already scanned: {skipped}")


@app.command()
def books():
    """List all imported books with chapter counts, chunk progress, and export folder slug."""
    settings = load_settings()
    factory = session_factory(settings.database_url)
    with factory() as session:
        rows = list(session.scalars(select(Book).order_by(Book.id)))
        if not rows:
            typer.echo("No books imported.")
            return
        chapter_counts = dict(session.execute(
            select(Chapter.book_id, func.count(Chapter.id)).group_by(Chapter.book_id)
        ).all())
        chunk_counts = {
            book_id: (completed, total)
            for book_id, completed, total in session.execute(
                select(
                    Chapter.book_id,
                    func.coalesce(func.sum(case((Chunk.status == "completed", 1), else_=0)), 0),
                    func.count(Chunk.id),
                )
                .join(Chunk, Chunk.chapter_id == Chapter.id)
                .group_by(Chapter.book_id)
            ).all()
        }
        for book in rows:
            chapters = chapter_counts.get(book.id, 0)
            completed, total = chunk_counts.get(book.id, (0, 0))
            slug = safe_book_slug(book.title)
            typer.echo(
                f"ID {book.id} | {book.title} | chapters: {chapters} | "
                f"chunks: {completed}/{total} | slug: {slug}"
            )


@app.command()
def status(book_id: int = typer.Option(...)):
    settings = load_settings()
    typer.echo(str(status_book(session_factory(settings.database_url), book_id)))


@app.command("name-approve")
def name_approve(book_id: int = typer.Option(...), name: str = typer.Option(...),
                 thai: str = typer.Option(...), alias: list[str] = typer.Option([])):
    settings = load_settings()
    with session_factory(settings.database_url).begin() as session:
        approve_name(session, book_id, name, thai, alias or None)
    typer.echo(f"Approved {name} -> {thai}")


@app.command()
def export(book_id: int = typer.Option(...), combined: bool = False, allow_incomplete: bool = False,
           output: Path = Path("data/output")):
    settings = load_settings()
    paths = export_book(session_factory(settings.database_url), book_id, output, combined, allow_incomplete)
    typer.echo(f"Exported {len(paths)} files to {output}")


DEFAULT_EXPORT_ROOT = Path("data/output")
DEFAULT_READER_PATH = DEFAULT_EXPORT_ROOT / "shadow_slave"


def _resolve_book_export_path(factory, book_id: int, base_output: Path = DEFAULT_EXPORT_ROOT) -> Path:
    with factory() as session:
        book = session.get(Book, book_id)
        if book is None:
            raise ValueError(f"Unknown book ID {book_id}")
        return base_output / safe_book_slug(book.title)


def _resolve_reader_path(path: Path | None, book_id: int | None, base_output: Path = DEFAULT_EXPORT_ROOT) -> Path:
    if path is not None:
        return path
    if book_id is not None:
        factory = session_factory(load_settings().database_url)
        return _resolve_book_export_path(factory, book_id, base_output)
    return DEFAULT_READER_PATH


@app.command()
def read(path: Path | None = None, port: int = 8765, book_id: int | None = None):
    """Open a local reader for exported chapter TXT files."""
    serve_reader(_resolve_reader_path(path, book_id), port)


@app.command()
def review(book_id: int = typer.Option(...), port: int = 8766):
    """Compare source and translation, then edit saved paragraphs locally."""
    serve_review(session_factory(load_settings().database_url), book_id, port)


@app.command()
def dashboard(book_id: int = typer.Option(...), port: int = 8767):
    """Open a local dashboard to translate and retry chapter ranges."""
    settings = load_settings()
    def providers(cloud_only: bool):
        cloud = CloudClient(settings.cloud_api_key, settings.cloud_model, settings.cloud_base_url)
        local = None if cloud_only else LocalClient(settings.ollama_host, settings.ollama_model)
        return cloud, local
    serve_dashboard(session_factory(settings.database_url), book_id, settings, providers, port)


@app.command("build-reader")
def build_reader(path: Path | None = None, output: Path = Path("data/output/reader_site"),
                 book_id: int | None = None):
    """Build a static reader folder for private hosting."""
    count = build_reader_site(_resolve_reader_path(path, book_id), output)
    typer.echo(f"Built {count} chapters in {output}")


@app.command("check-reader")
def check_reader(book_id: int = typer.Option(...), path: Path | None = None):
    """Review exported chapters before publishing."""
    factory = session_factory(load_settings().database_url)
    folder = path if path is not None else _resolve_book_export_path(factory, book_id)
    issues = check_export(factory, book_id, folder)
    for issue in issues:
        typer.echo(issue)
    typer.echo(f"Reader check: {len(issues)} issue(s)")
    if issues:
        raise typer.Exit(code=1)


@app.command("deploy-reader")
def deploy_reader(book_id: int = typer.Option(...), worker: str = typer.Option(...),
                  output: Path = Path("data/output"), site: Path = Path("data/output/reader_site"),
                  sync_database_id: str = "", sync_database_name: str = "novel-reader-progress"):
    """Export, check, build, and deploy to an existing Cloudflare Worker."""
    if len(worker) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", worker):
        raise ValueError("Invalid Cloudflare Worker name")
    factory = session_factory(load_settings().database_url)
    paths = export_book(factory, book_id, output)
    if not paths:
        raise ValueError(f"Book {book_id} has no chapters to publish")
    folder = paths[0].parent
    issues = check_export(factory, book_id, folder)
    for issue in issues:
        typer.echo(issue)
    if issues:
        typer.echo(f"Deployment stopped: {len(issues)} reader issue(s)")
        raise typer.Exit(code=1)
    count = build_reader_site(folder, site)
    npx = shutil.which("npx")
    if not npx:
        raise ValueError("Node.js and npx are required to deploy; install Node.js first")
    wrangler = [npx, "--yes", "wrangler@4"]
    subprocess.run([*wrangler, "deployments", "list", "--name", worker], check=True)
    if sync_database_id:
        if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", sync_database_id):
            raise ValueError("Invalid Cloudflare D1 database ID")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", sync_database_name):
            raise ValueError("Invalid Cloudflare D1 database name")
        worker_script = resolve_project_path("cloudflare/reader-worker.js").resolve()
        migrations_dir = resolve_project_path("cloudflare/migrations").resolve()
        if not worker_script.is_file():
            raise ValueError(f"Cloudflare Worker script not found: {worker_script}")
        migration_files = sorted(migrations_dir.glob("*.sql"))
        if not migration_files:
            raise ValueError(f"No Cloudflare D1 migration files found in {migrations_dir}")
        with tempfile.TemporaryDirectory(prefix="novel-reader-deploy-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            config = (tmp_root / "reader-sync-wrangler.json").resolve()
            config.write_text(json.dumps({
                "name": worker,
                "main": str(worker_script),
                "compatibility_date": date.today().isoformat(),
                "keep_vars": True,
                "assets": {"directory": str(site.resolve()), "binding": "ASSETS", "run_worker_first": ["/api/sync"]},
                "d1_databases": [{"binding": "PROGRESS", "database_name": sync_database_name,
                                  "database_id": sync_database_id}],
            }, indent=2), encoding="utf-8")
            migrations = (tmp_root / "reader-sync-migrations.sql").resolve()
            migrations.write_text(
                "\n\n".join(path.read_text(encoding="utf-8") for path in migration_files),
                encoding="utf-8",
            )
            subprocess.run([*wrangler, "d1", "execute", sync_database_name, "--remote", "--file",
                            str(migrations), "--config", str(config)], check=True)
            subprocess.run([*wrangler, "deploy", "--config", str(config), "--no-autoconfig"], check=True)
    else:
        subprocess.run([*wrangler, "deploy", "--name", worker, "--assets", str(site.resolve()),
                        "--compatibility-date", date.today().isoformat(), "--keep-vars", "--no-autoconfig"], check=True)
    typer.echo(f"Deployed {count} chapters to existing Worker {worker}")


if __name__ == "__main__":
    app()

