"""Command-line interface for AI Scraper."""

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path

import click
import httpx
from rich.console import Console
from rich.table import Table

from news_crawler.ai_processor import AIProcessor
from news_crawler.config import AppConfig, load_config
from news_crawler.coordinator import CrawlCoordinator
from news_crawler.database import Database
from news_crawler.dedupe import DEFAULT_MIN_TITLE_LEN, run_dedupe
from news_crawler.digest import get_latest_valid_article_date, run_digest_update
from news_crawler.horse_comments import (
    comment_stats,
    import_csv_files,
    resolve_csv_paths,
    search_comments,
)
from news_crawler.name_suggest import (
    NameDictError,
    default_name_dict_path,
    fetch_names_from_pckeiba,
    load_name_dict,
    save_name_dict,
    suggest_names,
)
from news_crawler.reporting import generate_markdown_report, resolve_report_period
from news_crawler.target_exporter import TargetCommentExporter, get_latest_race_date

console = Console()


@click.group()
@click.version_option(version="0.1.0", prog_name="news-crawler")
def main() -> None:
    """News Scraping System CLI."""


def _parse_iso_week(value: str) -> date:
    """'2026-W44' / '2026W44' / '2026-44' -> Monday of that ISO week."""
    import re

    m = re.fullmatch(r"(\d{4})-?W?(\d{1,2})", value.strip(), flags=re.IGNORECASE)
    if not m:
        raise click.BadParameter(f"invalid ISO week {value!r} (expected e.g. 2026-W44)")
    try:
        return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    except ValueError as e:
        raise click.BadParameter(f"invalid ISO week {value!r}: {e}") from e


def _weeks_to_ranges(weeks: tuple[str, ...]) -> list[tuple[str, str]]:
    """ISO weeks -> [start, end) ISO timestamp ranges (Monday 00:00 to next Monday 00:00)."""
    ranges = []
    for w in weeks:
        monday = _parse_iso_week(w)
        ranges.append(
            (
                datetime.combine(monday, datetime.min.time()).isoformat(),
                datetime.combine(monday + timedelta(days=7), datetime.min.time()).isoformat(),
            )
        )
    return ranges


def _refresh_weekly_digests(
    app_config: AppConfig,
    *,
    days: int | None = None,
    date_range: tuple[str, str] | None = None,
) -> None:
    """Rewrite affected weekly digests (incl. wordcloud SVGs) after data changes.

    With ``days=None`` the update window is anchored to the latest article's
    published date (used after ``crawl``). ``days=N`` covers the trailing N-day
    window expanded to ISO week boundaries (used after ``enrich``, matching its
    scan window).
    """
    db = Database(app_config.crawler.database_path)
    try:
        disabled = app_config.digest_excluded_sources()
        start_d = end_d = None
        if date_range is not None:
            start_d, end_d = date_range
            days = None
        elif days is None:
            latest_date = get_latest_valid_article_date(
                db, exclude_source_keys=disabled or None
            )
            if latest_date is not None:
                start_d = (latest_date - timedelta(days=6)).isoformat()
                end_d = latest_date.isoformat()

        written, _, _ = run_digest_update(
            app_config,
            db,
            days=days,
            start_date=start_d,
            end_date=end_d,
            dedupe_first=True,
        )
        for path, n in written:
            console.print(f"  [green]Updated:[/green] {path} ({n} articles)")
    except Exception as e:
        console.print(f"[yellow]Warning: Failed to update digest/wordcloud:[/yellow] {e}")


def _submit_batch(
    processor: AIProcessor,
    app_config: AppConfig,
    db: Database,
    days: int,
    limit: int,
    retry_failed: bool,
    wait: bool,
    update_digest: bool,
    date_ranges: list[tuple[str, str]] | None = None,
    digest_range: tuple[str, str] | None = None,
) -> None:
    """`enrich --batch`: submit one Gemini batch job, optionally waiting for it."""
    try:
        sub = asyncio.run(
            processor.submit_batch(
                days=days, limit=limit, retry_failed=retry_failed, date_ranges=date_ranges
            )
        )
    except (ValueError, httpx.HTTPError) as e:
        console.print(f"[red]{e}[/red]")
        raise SystemExit(1) from e

    if sub["job_name"] is None:
        console.print("[dim]No eligible articles to submit.[/dim]")
        return
    console.print(
        f"Submitted batch job [cyan]{sub['job_name']}[/cyan] ({processor.config.model}): "
        f"{sub['articles']} articles in {sub['requests']} requests"
    )
    if not wait:
        console.print("Collect results later with: [bold]news-crawler enrich-collect[/bold]")
        return
    _collect_batches(
        processor, app_config, days, wait=True, update_digest=update_digest,
        digest_range=digest_range,
    )


def _collect_batches(
    processor: AIProcessor,
    app_config: AppConfig,
    days: int,
    *,
    wait: bool,
    update_digest: bool,
    digest_range: tuple[str, str] | None = None,
) -> None:
    try:
        stats = asyncio.run(processor.collect_batches(wait=wait))
    except (ValueError, httpx.HTTPError) as e:
        console.print(f"[red]{e}[/red]")
        raise SystemExit(1) from e

    console.print("\n[bold]Batch Collect Summary:[/bold]")
    console.print(f"  Jobs collected: {stats['collected']}")
    console.print(f"  Jobs closed without results: {stats['closed']}")
    console.print(f"  Jobs still running: {stats['open']}")
    console.print(f"  Success: [green]{stats['success']}[/green]")
    console.print(f"  Failed: [red]{stats['failed']}[/red]")
    console.print(f"  Skipped (changed since submit): {stats['skipped']}")

    if update_digest and stats["success"] > 0:
        console.print("[cyan]Updating weekly digests and wordcloud...[/cyan]")
        _refresh_weekly_digests(app_config, days=days, date_range=digest_range)


@main.command("enrich-collect")
@click.option(
    "--llm",
    type=str,
    default="gemini",
    help="Endpoint whose batch_api settings to use (default: gemini).",
)
@click.option(
    "--wait",
    is_flag=True,
    default=False,
    help="Poll until every open batch job has finished.",
)
@click.option(
    "--days",
    "-d",
    type=int,
    default=7,
    help="Window for the digest update after collecting (default: 7).",
)
@click.option(
    "--update-digest/--no-update-digest",
    default=True,
    help="Update affected weeks' digests and wordcloud after collecting (default: True).",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def enrich_collect(
    llm: str, wait: bool, days: int, update_digest: bool, config_dir: Path
) -> None:
    """Check Gemini batch jobs from `enrich --batch` and save finished results."""
    app_config = load_config(config_dir)
    db = Database(app_config.crawler.database_path)
    processor = AIProcessor(app_config.ai, db)
    processor.only_endpoint = llm
    _collect_batches(processor, app_config, days, wait=wait, update_digest=update_digest)


@main.command()
@click.option(
    "--source",
    "-s",
    "source_key",
    type=str,
    default=None,
    help="Target source key to crawl (e.g., 'openai'). If omitted, crawls all enabled sources.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Simulate crawl without persisting articles to database.",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
@click.option(
    "--update-digest/--no-update-digest",
    default=True,
    help="Update current week's digest and wordcloud after crawling (default: True).",
)
def crawl(
    source_key: str | None,
    dry_run: bool,
    sources_file: Path | None,
    config_dir: Path,
    update_digest: bool,
) -> None:
    """Execute scraping across registered AI information sources."""
    app_config = load_config(config_dir, sources_file=sources_file)
    coordinator = CrawlCoordinator(app_config)

    mode_text = "[yellow][DRY RUN][/yellow] " if dry_run else ""
    target_text = f"source: '{source_key}'" if source_key else "all enabled sources"
    console.print(f"{mode_text}Starting crawl for {target_text}...")

    run = asyncio.run(coordinator.crawl_all(source_key=source_key, dry_run=dry_run))

    # Results Table
    table = Table(title=f"Crawl Summary (Status: {run.status.upper()})")
    table.add_column("Source Key", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Fetched", justify="right")
    table.add_column("New", justify="right", style="green")
    table.add_column("Updated", justify="right", style="blue")
    table.add_column("Duration", justify="right")
    table.add_column("Error / Note", style="red")

    for res in run.results:
        status_style = "green" if res.status == "success" else "red"
        table.add_row(
            res.source_key,
            f"[{status_style}]{res.status}[/{status_style}]",
            str(res.article_count),
            str(res.new_count),
            str(res.updated_count),
            f"{res.duration_seconds}s",
            res.error_message or "",
        )

    console.print(table)
    console.print(
        f"Completed: Total New: [green]{run.new_count}[/green], "
        f"Updated: [blue]{run.updated_count}[/blue], "
        f"Success: {run.success_count}/{run.total_sources}"
    )

    if not dry_run and update_digest:
        console.print("[cyan]Updating current week's digest and wordcloud...[/cyan]")
        _refresh_weekly_digests(app_config)


@main.command()
@click.option(
    "--days",
    "-d",
    type=int,
    default=None,
    help="Number of days to include in report (default: 7).",
)
@click.option(
    "--start-date",
    type=str,
    default=None,
    help="Start date for report (YYYY-MM-DD).",
)
@click.option(
    "--end-date",
    type=str,
    default=None,
    help="End date for report (YYYY-MM-DD).",
)
@click.option(
    "--period",
    "-p",
    type=click.Choice(["week", "month", "quarter"]),
    default=None,
    help="Predefined period for report.",
)
@click.option(
    "--title",
    type=str,
    default=None,
    help="Custom report title (overrides config).",
)
@click.option(
    "--tags",
    "tags",
    type=str,
    multiple=True,
    help="Frontmatter tags (repeatable or comma-separated, e.g. --tags keiba,news).",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--category",
    "-c",
    type=str,
    default=None,
    help="Filter report by category (e.g. 'official', 'media').",
)
@click.option(
    "--exclude-source",
    "exclude_source_keys",
    type=str,
    multiple=True,
    help="Source key to exclude from report (repeatable, e.g. -x google_news_jra).",
)
@click.option(
    "--exclude-duplicates/--include-duplicates",
    default=False,
    help="Exclude articles marked as cross-source duplicates via 'news-crawler dedupe' "
    "(default: include).",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Output markdown file path "
    "(default: <report.output_dir>/<YYYY>/weekly_report_YYYYMMDD.md).",
)
@click.option(
    "--visualize/--no-visualize",
    default=None,
    help="Enable/disable word cloud (default: report.visualize in crawler.yaml).",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def report(
    days: int | None,
    start_date: str | None,
    end_date: str | None,
    period: str | None,
    title: str | None,
    tags: tuple[str, ...],
    sources_file: Path | None,
    category: str | None,
    exclude_source_keys: tuple[str, ...],
    exclude_duplicates: bool,
    output: Path | None,
    visualize: bool | None,
    config_dir: Path,
) -> None:
    """Generate Markdown report from crawled articles."""
    app_config = load_config(config_dir, sources_file=sources_file)
    db = Database(app_config.crawler.database_path)

    # Override config with CLI options
    report_cfg = app_config.report.model_copy()
    if title is not None:
        report_cfg.title = title
    if tags:
        parsed_tags: list[str] = []
        for t_item in tags:
            for t in t_item.split(","):
                t_clean = t.strip()
                if t_clean and t_clean not in parsed_tags:
                    parsed_tags.append(t_clean)
        report_cfg.tags = parsed_tags
    if visualize is not None:
        report_cfg.visualize = visualize

    if output is None:
        from datetime import datetime

        now = datetime.now()
        today_str = now.strftime("%Y%m%d")
        report_dir = report_cfg.output_dir or app_config.crawler.output_dir
        output = Path(report_dir) / f"{now.year}" / f"weekly_report_{today_str}.md"

    # Sources disabled in config (e.g. Google News aggregators) are excluded from
    # reports by default too, since old crawled articles remain in the database.
    disabled_source_keys = app_config.digest_excluded_sources()
    combined_exclude_source_keys = sorted(set(exclude_source_keys) | set(disabled_source_keys))

    try:
        md_content = generate_markdown_report(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            period=period,
            category=category,
            exclude_source_keys=combined_exclude_source_keys or None,
            exclude_duplicates=exclude_duplicates,
            output_path=output,
            report_config=report_cfg,
        )
        console.print(f"[green]Report generated successfully:[/green] {output}")
        console.print(f"Total report size: {len(md_content.splitlines())} lines")
    except ValueError as e:
        console.print(f"[red]Error:[/red] {e}")
        ctx = click.get_current_context()
        click.echo(ctx.get_help())
        ctx.exit(1)


@main.command()
@click.option(
    "--days",
    "-d",
    type=int,
    default=7,
    help="Number of days to include in enrichment (default: 7).",
)
@click.option(
    "--week",
    "weeks",
    multiple=True,
    help="Enrich only this ISO week (e.g. 2026-W44). Repeatable. Overrides --days.",
)
@click.option(
    "--limit",
    "-l",
    type=int,
    default=None,
    help="Max articles to process (default: ai.max_articles_per_run).",
)
@click.option(
    "--retry-failed",
    is_flag=True,
    default=False,
    help="Include failed articles in enrichment.",
)
@click.option(
    "--llm",
    type=str,
    default=None,
    help="Use only this endpoint from ai.endpoints (e.g. gemini). Default: ai.endpoint_order.",
)
@click.option(
    "--batch/--no-batch",
    default=None,
    help="Submit to the Gemini Batch API (half price, async) instead of calling the LLM now. "
    "Default: on when --llm gemini, off otherwise. Collect results with enrich-collect.",
)
@click.option(
    "--wait",
    is_flag=True,
    default=False,
    help="With --batch: poll until the job finishes and save results right away.",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--include-crawl-only/--exclude-crawl-only",
    default=True,
    help="Summarize crawl-only sources (digest: false) too (default: True). "
    "Use --exclude-crawl-only to skip them.",
)
@click.option(
    "--update-digest/--no-update-digest",
    default=True,
    help="Update affected weeks' digests and wordcloud after enriching (default: True).",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def enrich(
    days: int,
    weeks: tuple[str, ...],
    limit: int | None,
    retry_failed: bool,
    llm: str | None,
    batch: bool | None,
    wait: bool,
    sources_file: Path | None,
    include_crawl_only: bool,
    update_digest: bool,
    config_dir: Path,
) -> None:
    """Enrich articles with AI-generated Japanese title and summary."""
    # Validate --week first so a typo fails fast regardless of config.
    date_ranges = _weeks_to_ranges(weeks) if weeks else None
    digest_range = None
    if weeks:
        mondays = sorted(_parse_iso_week(w) for w in weeks)
        digest_range = (mondays[0].isoformat(), (mondays[-1] + timedelta(days=6)).isoformat())

    app_config = load_config(config_dir, sources_file=sources_file)

    if not app_config.ai.enabled:
        console.print("[yellow]AI enrichment is disabled in configuration.[/yellow]")
        return

    if limit is None:
        limit = app_config.ai.max_articles_per_run

    if batch is None:
        # `--llm gemini` means the Gemini Batch API unless --no-batch is given.
        batch = llm == "gemini"

    db = Database(app_config.crawler.database_path)
    processor = AIProcessor(app_config.ai, db)
    processor.only_endpoint = llm
    if not include_crawl_only:
        processor.exclude_source_keys = app_config.crawl_only_sources()

    if wait and not batch:
        console.print("[red]--wait is only valid with --batch[/red]")
        raise SystemExit(1)
    if batch:
        _submit_batch(
            processor, app_config, db, days, limit, retry_failed, wait, update_digest,
            date_ranges=date_ranges, digest_range=digest_range,
        )
        return

    scope = ", ".join(weeks) if weeks else f"last {days} days"
    console.print(f"Starting AI enrichment for articles from {scope}...")
    console.print(f"Max articles: {limit}, Retry failed: {retry_failed}")

    try:
        stats = asyncio.run(
            processor.enrich_articles(
                days=days, limit=limit, retry_failed=retry_failed, date_ranges=date_ranges
            )
        )
    except (RuntimeError, ValueError) as e:
        console.print(f"[red]{e}[/red]")
        raise SystemExit(1) from e
    if stats["total"] == 0:
        # select_endpoint is skipped when nothing is eligible, so printing it
        # would misleadingly show "None" and suggest an endpoint problem.
        counts = db.count_enrich_candidates(
            days=days,
            retry_failed=retry_failed,
            prompt_version=app_config.ai.prompt_version,
        )
        console.print(
            "[dim]No eligible articles "
            f"(excluded duplicates: {counts['excluded_duplicates']}, "
            f"outside period: {counts['outside_window']})[/dim]"
        )
    else:
        console.print(
            f"LLM endpoint: [cyan]{processor.active_endpoint}[/cyan] ({processor.config.model})"
        )

    console.print("\n[bold]Enrichment Summary:[/bold]")
    console.print(f"  Total processed: {stats['total']}")
    console.print(f"  Success: [green]{stats['success']}[/green]")
    console.print(f"  Failed: [red]{stats['failed']}[/red]")
    console.print(f"  Skipped: {stats['skipped']}")

    if update_digest and stats["success"] > 0:
        console.print("[cyan]Updating weekly digests and wordcloud...[/cyan]")
        _refresh_weekly_digests(app_config, days=days, date_range=digest_range)


def _print_name_suggestions(db: Database, app_config: AppConfig, queries: list[str]) -> None:
    """Print もしかして candidates for 0-hit queries (never rewrites the query)."""
    dict_path = default_name_dict_path(app_config.crawler.database_path)
    if not dict_path.exists():
        console.print(
            "[dim]名前辞書がありません: uv run news-crawler names-sync を実行してください[/dim]"
        )
        return
    entries = load_name_dict(dict_path)
    if not entries:
        return
    seen_queries: set[str] = set()
    for q in queries:
        if not q or not q.strip() or q in seen_queries:
            continue
        seen_queries.add(q)
        for sug in suggest_names(q, entries):
            hits = len(db.find_articles_by_keywords([sug.name], in_content=True))
            console.print(
                f"もしかして: {sug.name}（{sug.label}・記事 {hits} 件）"
            )


@main.command("names-sync")
@click.option(
    "--dsn",
    type=str,
    default=None,
    help=(
        "PC-KEIBA DSN (default: env PCKEIBA_DSN or "
        "postgresql://postgres@localhost:5432/pckeiba). "
        "Password via PGPASSWORD or ~/.pgpass."
    ),
)
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Output TSV path (default: name_dict.tsv next to the articles DB).")
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def names_sync(dsn: str | None, out: Path | None, config_dir: Path) -> None:
    """Snapshot horse/jockey/trainer names from PC-KEIBA into a local TSV."""
    import os
    from collections import Counter

    app_config = load_config(config_dir)
    dsn = dsn or os.environ.get("PCKEIBA_DSN") or "postgresql://postgres@localhost:5432/pckeiba"
    try:
        entries = fetch_names_from_pckeiba(dsn)
    except NameDictError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise SystemExit(1) from e
    path = out or default_name_dict_path(app_config.crawler.database_path)
    save_name_dict(path, entries)
    counts = Counter(e.kind for e in entries)
    per_kind = ", ".join(
        f"{kind}: {counts.get(kind, 0)}" for kind in ("horse", "jockey", "trainer")
    )
    console.print(f"[green]Wrote {len(entries)} names ({per_kind}) to[/green] {path}")


@main.command("suggest-name")
@click.argument("queries", nargs=-1, required=True)
@click.option("--limit", "-l", type=int, default=5, show_default=True,
              help="Max candidates per query.")
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def suggest_name_cmd(queries: tuple[str, ...], limit: int, config_dir: Path) -> None:
    """Suggest canonical horse/jockey/trainer names for possibly misspelled QUERIES."""
    app_config = load_config(config_dir)
    db = Database(app_config.crawler.database_path)
    dict_path = default_name_dict_path(app_config.crawler.database_path)
    if not dict_path.exists():
        console.print(
            "[yellow]名前辞書がありません: "
            "uv run news-crawler names-sync を実行してください[/yellow]"
        )
        return
    entries = load_name_dict(dict_path)
    for q in queries:
        suggestions = suggest_names(q, entries, limit=limit)
        if not suggestions:
            console.print(f"[dim]{q}: 候補なし（正しい表記か、近い名前がありません）[/dim]")
            continue
        for sug in suggestions:
            hits = len(db.find_articles_by_keywords([sug.name], in_content=True))
            exact = " (loose exact)" if sug.loose_exact else ""
            console.print(
                f"{q} -> {sug.name}（{sug.label}・score {sug.score:.2f}{exact}・記事 {hits} 件）"
            )


@main.command()
@click.argument("query", type=str)
@click.option(
    "--category",
    "-c",
    type=str,
    default=None,
    help="Filter by category.",
)
@click.option(
    "--limit",
    "-l",
    type=int,
    default=10,
    help="Max search results (default: 10).",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def search(query: str, category: str | None, limit: int, config_dir: Path) -> None:
    """Search articles using SQLite FTS5 full-text index."""
    app_config = load_config(config_dir)
    db = Database(app_config.crawler.database_path)

    results = db.search_articles(query, category=category, limit=limit)

    if not results:
        console.print(f"[yellow]No articles found matching query:[/yellow] '{query}'")
        tokens = [t for t in query.split() if t]
        queries = [query] + ([t for t in tokens if t != query] if len(tokens) > 1 else [])
        _print_name_suggestions(db, app_config, queries)
        return

    console.print(f"[green]Found {len(results)} matches for '[bold]{query}[/bold]':[/green]\n")
    for idx, res in enumerate(results, 1):
        art = res.article
        pub_date = art.published_at.strftime("%Y-%m-%d") if art.published_at else "No date"

        # Show Japanese title if available, otherwise original title
        display_title = art.title_ja if art.title_ja else art.title
        console.print(f"[bold cyan]{idx}. {display_title}[/bold cyan]")
        console.print(f"   URL: [blue]{art.url}[/blue]")
        meta_line = (
            f"   Category: [magenta]{art.category}[/magenta] | "
            f"Source: [yellow]{art.source_key}[/yellow] | Date: {pub_date}"
        )
        console.print(meta_line)
        if res.snippet:
            console.print(f"   Snippet: {res.snippet}")
        console.print()


@main.command()
@click.argument("keywords", nargs=-1, required=True)
@click.option("--since", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="Start date (inclusive, YYYY-MM-DD).")
@click.option("--until", type=click.DateTime(["%Y-%m-%d"]), default=None,
              help="End date (inclusive, YYYY-MM-DD).")
@click.option("--days", "-d", type=int, default=None,
              help="Last N days (ignored when --since is given).")
@click.option("--in-content", is_flag=True, default=False,
              help="Also match the article body (noisier: result lists etc.).")
@click.option("--include-duplicates", is_flag=True, default=False,
              help="Keep articles marked as duplicates by dedupe.")
@click.option("--match-all", is_flag=True, default=False,
              help="Require every keyword (AND) instead of any (OR), e.g. race name + horse name.")
@click.option("--out", "-o", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write Markdown to this file instead of stdout.")
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def topic(
    keywords: tuple[str, ...],
    since: datetime | None,
    until: datetime | None,
    days: int | None,
    in_content: bool,
    include_duplicates: bool,
    match_all: bool,
    out: Path | None,
    config_dir: Path,
) -> None:
    """Timeline of every article mentioning KEYWORDS, oldest first, as Markdown.

    KEYWORDS are OR-matched by default, AND-matched with --match-all.
    """
    from news_crawler.topic import collapse_same_story, find_topic_articles, render_topic

    app_config = load_config(config_dir)
    db = Database(app_config.crawler.database_path)

    start = since.date() if since else None
    if start is None and days is not None:
        start = date.today() - timedelta(days=days - 1)
    end = until.date() if until else None

    arts = find_topic_articles(
        db, list(keywords), start=start, end=end,
        in_content=in_content, include_duplicates=include_duplicates,
        match_all=match_all,
    )
    if not arts:
        joiner = " × " if match_all else " / "
        console.print(f"[yellow]No articles found for:[/yellow] {joiner.join(keywords)}")
        missing = [
            kw for kw in keywords
            if not db.find_articles_by_keywords([kw], in_content=True)
        ]
        _print_name_suggestions(db, app_config, missing)
        return

    items = collapse_same_story(arts)
    names = {k: src.name for k, src in app_config.sources.items()}
    md = render_topic(list(keywords), items, names, start=start, end=end, match_all=match_all)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        console.print(
            f"[green]Wrote {len(items)} stories ({len(arts)} articles) to[/green] {out}"
        )
    else:
        click.echo(md, nl=False)


@main.command()
@click.option(
    "--days",
    "-d",
    type=int,
    default=None,
    help="Number of days to include (default: 7).",
)
@click.option(
    "--start-date",
    type=str,
    default=None,
    help="Start date for the scan (YYYY-MM-DD).",
)
@click.option(
    "--end-date",
    type=str,
    default=None,
    help="End date for the scan (YYYY-MM-DD).",
)
@click.option(
    "--period",
    "-p",
    type=click.Choice(["week", "month", "quarter"]),
    default=None,
    help="Predefined period for the scan.",
)
@click.option(
    "--min-title-len",
    type=int,
    default=DEFAULT_MIN_TITLE_LEN,
    help=f"Minimum normalized title length to consider for matching "
    f"(default: {DEFAULT_MIN_TITLE_LEN}).",
)
@click.option(
    "--dry-run/--apply",
    "dry_run",
    default=True,
    help="Preview detected duplicates without writing to the database (default: dry-run).",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def dedupe(
    days: int | None,
    start_date: str | None,
    end_date: str | None,
    period: str | None,
    min_title_len: int,
    dry_run: bool,
    sources_file: Path | None,
    config_dir: Path,
) -> None:
    """Detect and mark cross-source duplicate articles (same story, different outlet).

    Matches are based on exact normalized-title equality across different
    sources within the scanned window; the earliest-published article in each
    cluster is kept as canonical. Idempotent and safe to re-run.
    """
    app_config = load_config(config_dir, sources_file=sources_file)
    db = Database(app_config.crawler.database_path)

    try:
        start_at, end_at, _mode = resolve_report_period(days, start_date, end_date, period)
    except ValueError as e:
        console.print(f"[red]Error:[/red] {e}")
        ctx = click.get_current_context()
        click.echo(ctx.get_help())
        ctx.exit(1)
        return

    matches = run_dedupe(
        db, start_at, end_at, dry_run=dry_run, min_title_len=min_title_len,
        secondary_sources=app_config.secondary_sources(),
    )

    mode_text = "[yellow][DRY RUN][/yellow] " if dry_run else ""
    if not matches:
        console.print(f"{mode_text}No cross-source duplicates found.")
        return

    table = Table(title=f"{'[DRY RUN] ' if dry_run else ''}Detected Duplicates ({len(matches)})")
    table.add_column("Canonical Source", style="green")
    table.add_column("Canonical Title", overflow="fold")
    table.add_column("Duplicate Source", style="yellow")
    table.add_column("Duplicate Title", overflow="fold")
    table.add_column("Score", justify="right")

    for m in matches:
        table.add_row(
            m.canonical.source_key,
            m.canonical.title,
            m.duplicate.source_key,
            m.duplicate.title,
            f"{m.score:.2f}",
        )

    console.print(table)
    if dry_run:
        console.print(
            f"{len(matches)} duplicate(s) detected. Re-run with [bold]--apply[/bold] "
            "to persist."
        )
    else:
        console.print(f"[green]{len(matches)} duplicate(s) marked in the database.[/green]")


@main.command("list-sources")
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def list_sources(sources_file: Path | None, config_dir: Path) -> None:
    """List all registered sources from configuration."""
    app_config = load_config(config_dir, sources_file=sources_file)

    table = Table(title="Registered AI Sources")
    table.add_column("Key", style="cyan")
    table.add_column("Name", style="bold")
    table.add_column("Category", style="magenta")
    table.add_column("Fetch Method", style="green")
    table.add_column("Status", style="yellow")
    table.add_column("Target / Feed URL")

    for key, src in sorted(app_config.sources.items()):
        status = "[green]Enabled[/green]" if src.enabled else "[dim]Disabled[/dim]"
        url = src.feed_url or src.list_url or src.base_url
        table.add_row(key, src.name, src.category, src.fetch_method.value, status, url)

    console.print(table)


@main.command()
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def stats(sources_file: Path | None, config_dir: Path) -> None:
    """Show database statistics."""
    app_config = load_config(config_dir, sources_file=sources_file)
    db = Database(app_config.crawler.database_path)
    info = db.get_stats()

    console.print("[bold]Database Statistics:[/bold]")
    console.print(f"  Total Sources: {info['total_sources']}")
    console.print(f"  Total Articles: {info['total_articles']}")
    console.print("  Articles per Category:")
    for cat, count in info["categories"].items():
        console.print(f"    - [magenta]{cat}[/magenta]: {count}")

    # AI statistics
    if "ai_status" in info and info["ai_status"]:
        console.print("\n[bold]AI Processing Status:[/bold]")
        for status, count in info["ai_status"].items():
            color = "green" if status == "completed" else "yellow" if status == "pending" else "red"
            console.print(f"  {status.capitalize()}: [{color}]{count}[/{color}]")



@main.command("export-comments")
@click.option(
    "--date",
    "-d",
    "target_date",
    type=str,
    default=None,
    help="Target race date (YYYY-MM-DD). Defaults to latest date in database.",
)
@click.option(
    "--race",
    "-r",
    "race_filter",
    type=str,
    default=None,
    help="Filter by specific race name or keyword (e.g. 'ながつき', '大阪スポーツ杯').",
)
@click.option(
    "--venue",
    "-v",
    "venue_filter",
    type=str,
    default=None,
    help="Filter by venue (e.g. '中山', '阪神').",
)
@click.option(
    "--race-num",
    "race_num_filter",
    type=int,
    default=None,
    help="Filter by race number (1-12).",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Output CSV file path (defaults to output/target_comments_YYYYMMDD.csv).",
)
@click.option(
    "--format",
    "format_type",
    type=click.Choice(["target", "simple"]),
    default="target",
    help="CSV format: 'target' (開催名,レースID,コメント [推奨]) or 'simple' (レースID,コメント).",
)
@click.option(
    "--encoding",
    type=str,
    default="cp932",
    help="Output CSV encoding (default: 'cp932' for Windows TARGET compatibility, or 'utf-8').",
)
@click.option(
    "--kai",
    type=int,
    default=None,
    help="Manual override for Kaiji (回次).",
)
@click.option(
    "--nichi",
    type=int,
    default=None,
    help="Manual override for Nichime (日次).",
)
@click.option(
    "--schedule",
    "schedule_str",
    type=str,
    default=None,
    help="Manual schedule specification, e.g. '中山:4:5,阪神:4:5' (場:回:日).",
)
@click.option(
    "--single-line/--multi-line",
    "single_line",
    default=True,
    help="Flatten comments into a single line per race (default: single-line for TARGET).",
)
@click.option(
    "--preview/--no-preview",
    default=True,
    help="Display table preview of exported comments in terminal (default: enabled).",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def export_comments(
    target_date: str | None,
    race_filter: str | None,
    venue_filter: str | None,
    race_num_filter: int | None,
    output: Path | None,
    format_type: str,
    encoding: str,
    kai: int | None,
    nichi: int | None,
    schedule_str: str | None,
    single_line: bool,
    preview: bool,
    sources_file: Path | None,
    config_dir: Path,
) -> None:
    """Export race-specific news and comments to CSV for TARGET frontier JV bulk import."""
    app_config = load_config(config_dir, sources_file=sources_file)
    db = Database(app_config.crawler.database_path)

    # Determine target date
    if not target_date:
        target_date = get_latest_race_date(db)
        console.print(
            f"[dim]No date specified. Using latest available date: [bold]{target_date}[/bold][/dim]"
        )

    # Parse schedule overrides if given
    schedule_overrides: dict[str, tuple[int, int]] = {}
    if schedule_str:
        for part in schedule_str.split(","):
            items = part.strip().split(":")
            if len(items) == 3:
                s_venue = items[0].strip()
                s_kai = int(items[1].strip())
                s_nichi = int(items[2].strip())
                schedule_overrides[s_venue] = (s_kai, s_nichi)

    disabled_source_keys = [key for key, src in app_config.sources.items() if not src.enabled]
    exporter = TargetCommentExporter(db)
    comments = exporter.extract_race_comments(
        target_date=target_date,
        race_filter=race_filter,
        venue_filter=venue_filter,
        race_num_filter=race_num_filter,
        manual_kai=kai,
        manual_nichi=nichi,
        schedule_overrides=schedule_overrides or None,
        exclude_source_keys=disabled_source_keys or None,
    )

    if not comments:
        filter_desc = []
        if race_filter:
            filter_desc.append(f"race='{race_filter}'")
        if venue_filter:
            filter_desc.append(f"venue='{venue_filter}'")
        if race_num_filter:
            filter_desc.append(f"R={race_num_filter}")
        desc_str = f" ({', '.join(filter_desc)})" if filter_desc else ""
        console.print(f"[yellow]No race comments found for {target_date}{desc_str}.[/yellow]")
        return

    # Determine output path
    if output is None:
        safe_date = target_date.replace("-", "")
        suffix = f"_{race_filter}" if race_filter else ""
        output = Path(app_config.crawler.output_dir) / f"target_comments_{safe_date}{suffix}.csv"

    out_path = exporter.export_to_file(
        items=comments,
        output_path=output,
        format_type=format_type,  # type: ignore[arg-type]
        encoding=encoding,
        single_line=single_line,
    )

    console.print(
        f"[bold green]Successfully exported {len(comments)} race comment(s) to:[/bold green] "
        f"[cyan]{out_path}[/cyan] [dim](Encoding: {encoding.upper()})[/dim]"
    )

    if preview:
        table = Table(title=f"TARGET Frontier JV Export Preview ({target_date})")
        table.add_column("Race ID (16桁)", style="cyan", no_wrap=True)
        table.add_column("開催", style="magenta", no_wrap=True)
        table.add_column("レース名", style="bold green")
        table.add_column("記事数", justify="right")
        table.add_column("コメント冒頭 (抜粋)", style="dim")

        for it in comments:
            # Extract first comment line or snippet
            snippet = it.comment_text.replace("\n", " ")
            if len(snippet) > 60:
                snippet = snippet[:57] + "..."
            table.add_row(
                it.race_id,
                f"{it.kaisai_name} {it.race_num}R",
                it.race_name,
                str(len(it.source_articles)),
                snippet,
            )

        console.print(table)

    console.print(
        "\n[bold]TARGET frontier JV インポート手順:[/bold]\n"
        "  1. TARGET メインメニュー > [bold]ファイルからのコメント等一括登録[/bold] を開く\n"
        "  2. [bold]レースコメントのインポート[/bold] を選択\n"
        f"  3. [cyan]{out_path}[/cyan] を指定して取り込みを実行（上書き／後に結合 等を選択）\n"
    )




@main.command()
@click.option("--days", "-d", type=int, default=None, help="Last N days (default: 7).")
@click.option("--start-date", type=str, default=None, help="Start date (YYYY-MM-DD).")
@click.option("--end-date", type=str, default=None, help="End date (YYYY-MM-DD).")
@click.option(
    "--only-summarized",
    is_flag=True,
    default=False,
    help="Only list articles that have an AI summary (skip weeks with none).",
)
@click.option(
    "--exclude-duplicates/--include-duplicates",
    default=True,
    help="Exclude cross-source duplicates marked by 'dedupe' (default: exclude).",
)
@click.option(
    "--visualize/--no-visualize",
    default=None,
    help="Enable/disable word cloud (default: report.visualize in crawler.yaml).",
)
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Root directory (default: report.output_dir). "
    "Files go to <root>/<YYYY>/digest_<YYYY>-W<ww>.md.",
)
@click.option(
    "--sources-file",
    "-f",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to custom sources configuration YAML file.",
)
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def digest(
    days: int | None,
    start_date: str | None,
    end_date: str | None,
    only_summarized: bool,
    exclude_duplicates: bool,
    visualize: bool | None,
    output_dir: Path | None,
    sources_file: Path | None,
    config_dir: Path,
) -> None:
    """Write one Markdown file per ISO week (<root>/<YYYY>/digest_<YYYY>-W<ww>.md)
    with AI summaries.
    """
    app_config = load_config(config_dir, sources_file=sources_file)
    db = Database(app_config.crawler.database_path)
    try:
        written, skipped, (start_monday, end_sunday) = run_digest_update(
            app_config,
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            only_summarized=only_summarized,
            exclude_duplicates=exclude_duplicates,
            visualize=visualize,
            output_dir=output_dir,
        )
    except ValueError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise SystemExit(1) from e

    root = output_dir or Path(app_config.report.output_dir or app_config.crawler.output_dir)
    for path, n in written:
        console.print(f"  {path}  ({n})")
    for wk in skipped:
        console.print(
            f"[yellow]Skipped {wk}: outside {start_monday}..{end_sunday} "
            "(re-dated article; writing it would overwrite that week's digest)[/yellow]"
        )
    console.print(f"[green]Wrote {len(written)} weekly digest(s) under {root}[/green]")


def _default_goku_comment_dir(app_config: AppConfig) -> Path | None:
    """`10_KEIBA/30_日刊極ウマ/短評談話`, next to the report output dir (10_KEIBA/10_News_crawl)."""
    if not app_config.report.output_dir:
        return None
    return Path(app_config.report.output_dir).expanduser().parent / "30_日刊極ウマ" / "短評談話"


@main.command("import-goku-comments")
@click.option(
    "--dir",
    "csv_dir",
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    default=None,
    help="Directory of scraper CSVs (YYYYMMDD.csv). Default: 10_KEIBA/30_日刊極ウマ/短評談話 "
    "next to report.output_dir.",
)
@click.option(
    "--date",
    "-d",
    "dates",
    multiple=True,
    help="Race date YYYYMMDD to import (repeatable). Default: every CSV in the directory.",
)
@click.option("--dry-run", is_flag=True, help="Count rows without writing to the database.")
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def import_goku_comments(
    csv_dir: Path | None, dates: tuple[str, ...], dry_run: bool, config_dir: Path
) -> None:
    """Import 極ウマ 短評・関係者談話 CSVs into the horse_comments table (idempotent)."""
    app_config = load_config(config_dir)
    directory = csv_dir or _default_goku_comment_dir(app_config)
    if directory is None:
        console.print("[red]Error:[/red] --dir is required when report.output_dir is not set.")
        raise SystemExit(1)
    paths = resolve_csv_paths(directory, list(dates) or None)
    missing = [p for p in paths if not p.exists()]
    if missing:
        for p in missing:
            console.print(f"[red]Not found:[/red] {p}")
        raise SystemExit(1)
    if not paths:
        console.print(f"[yellow]No YYYYMMDD.csv files in {directory}[/yellow]")
        return

    db = Database(app_config.crawler.database_path)
    stats = import_csv_files(db, paths, dry_run=dry_run)
    prefix = "(dry-run) " if dry_run else ""
    console.print(
        f"{prefix}Files: {stats.files}  Inserted: {stats.inserted}  Updated: {stats.updated}  "
        f"Unchanged: {stats.unchanged}  Skipped: {stats.skipped}"
    )
    if not dry_run:
        info = comment_stats(db)
        console.print(
            f"horse_comments: {info['rows']} rows (談話あり {info['with_danwa']}) "
            f"{info['first']} .. {info['last']}"
        )


@main.command("search-comments")
@click.argument("query", required=False, default="")
@click.option("--horse", help="Horse name (substring).")
@click.option("--speaker", help="Speaker of the 談話, e.g. 畠山師 (substring).")
@click.option("--from", "date_from", help="From race date (YYYY-MM-DD).")
@click.option("--to", "date_to", help="To race date (YYYY-MM-DD).")
@click.option("--venue", help="Venue name (東京) or JRA code (05).")
@click.option("--limit", "-l", default=50, show_default=True, help="Max rows.")
@click.option(
    "--config-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default="config",
    help="Path to configuration directory.",
)
def search_comments_cmd(
    query: str,
    horse: str | None,
    speaker: str | None,
    date_from: str | None,
    date_to: str | None,
    venue: str | None,
    limit: int,
    config_dir: Path,
) -> None:
    """Search imported 短評・関係者談話 (full text over horse, speaker, 短評, 談話, race name)."""
    if not any([query, horse, speaker, date_from, date_to, venue]):
        console.print("[red]Error:[/red] give a QUERY or at least one filter option.")
        raise SystemExit(1)
    app_config = load_config(config_dir)
    db = Database(app_config.crawler.database_path)
    results = search_comments(
        db,
        query,
        horse=horse,
        speaker=speaker,
        date_from=date_from,
        date_to=date_to,
        venue=venue,
        limit=limit,
    )
    if not results:
        console.print("[yellow]No matching comments.[/yellow]")
        queries = [v for v in [query, horse, speaker] if v]
        _print_name_suggestions(db, app_config, queries)
        return
    table = Table(title=f"短評・談話: {len(results)} 件")
    table.add_column("レース", no_wrap=True)
    table.add_column("馬番", justify="right")
    table.add_column("馬名", no_wrap=True)
    table.add_column("短評", no_wrap=True)
    table.add_column("談話")
    for c in results:
        talk = f"（{c.speaker}{c.arrow}）{c.danwa}" if c.danwa else ""
        race = c.race_label + (f" {c.race_name}" if c.race_name else "")
        table.add_row(race, str(c.umaban), c.horse_name, c.tanpyo, talk)
    console.print(table)


if __name__ == "__main__":
    main()
