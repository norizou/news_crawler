"""Crawl-only sources (``digest: false``): stored in the DB, kept out of the digest.

They still feed ``topic`` / ``search`` / ``export-comments``; the digest, its
wordcloud and default ``enrich`` leave them out, and ``dedupe`` never lets one of
them be the canonical copy (the digest would otherwise lose the story).
"""

from datetime import datetime, timedelta
from pathlib import Path

from news_crawler.config import AppConfig, load_config
from news_crawler.database import Database
from news_crawler.dedupe import find_duplicate_matches, run_dedupe
from news_crawler.digest import run_digest_update
from news_crawler.models import Article, FetchMethod, SourceConfig


def _src(key: str, **kw) -> SourceConfig:
    return SourceConfig(
        key=key, name=key, category="keiba", fetch_method=FetchMethod.RSS,
        base_url=f"https://{key}.example.com", **kw,
    )


def _art(n: int, source_key: str, title: str, published_at: datetime) -> Article:
    return Article(
        source_key=source_key,
        url=f"https://{source_key}.example.com/{n}",
        normalized_url=f"https://{source_key}.example.com/{n}",
        title=title,
        summary="要約",
        published_at=published_at,
        fetched_at=published_at + timedelta(minutes=10),
        category="keiba",
    )


def _config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "crawler.yaml").write_text(
        f'crawler:\n  database_path: "{tmp_path / "t.db"}"\n'
        f'  output_dir: "{tmp_path / "out"}"\n'
        f'report:\n  output_dir: "{tmp_path / "out"}"\n  visualize: false\n',
        encoding="utf-8",
    )
    (cfg / "sources.yaml").write_text(
        """
sources:
  netkeiba:
    name: netkeiba
    fetch_method: rss
    enabled: true
    base_url: https://netkeiba.example.com
  sanspo:
    name: サンスポ
    fetch_method: html
    enabled: true
    digest: false
    base_url: https://sanspo.example.com
  old:
    name: 停止中
    fetch_method: rss
    enabled: false
    base_url: https://old.example.com
""",
        encoding="utf-8",
    )
    return cfg


def test_source_config_digest_flag_and_helpers(tmp_path: Path):
    app: AppConfig = load_config(_config(tmp_path))
    assert app.sources["netkeiba"].digest is True  # default
    assert app.sources["sanspo"].digest is False
    assert sorted(app.digest_excluded_sources()) == ["old", "sanspo"]
    assert app.crawl_only_sources() == ["sanspo"]
    assert app.secondary_sources() == {"old", "sanspo"}


def test_enrich_skips_crawl_only_sources(tmp_path: Path):
    import asyncio

    from news_crawler.ai_processor import AIProcessor
    from news_crawler.config import AIConfig

    db = Database(tmp_path / "p.db")
    db.upsert_source(_src("sanspo", digest=False))
    db.upsert_article(_art(1, "sanspo", "サンスポだけの記事", datetime.now() - timedelta(hours=1)))
    proc = AIProcessor(AIConfig(enabled=True), db)
    proc.exclude_source_keys = ["sanspo"]
    stats = asyncio.run(proc.enrich_articles(days=2))
    assert stats["total"] == 0  # nothing sent to the LLM


def test_dedupe_never_picks_crawl_only_source_as_canonical():
    title = "ジュウリョクピエロが帰厩後初時計を出す"
    early = _art(1, "sanspo", title, datetime(2026, 9, 24, 12, 0))
    late = _art(2, "netkeiba", title, datetime(2026, 9, 24, 12, 5))
    early.id, late.id = 1, 2

    default = find_duplicate_matches([early, late])
    assert default[0].canonical.source_key == "sanspo"  # earliest wins by default

    m = find_duplicate_matches([early, late], secondary_sources={"sanspo"})
    assert m[0].canonical.source_key == "netkeiba"
    assert m[0].duplicate.source_key == "sanspo"


def test_digest_excludes_crawl_only_but_keeps_shared_story(tmp_path: Path):
    app = load_config(_config(tmp_path))
    db = Database(app.crawler.database_path)
    for key in app.sources:
        db.upsert_source(app.sources[key].model_copy(update={"key": key}))
    t = datetime(2026, 9, 24, 12, 0)
    title = "ジュウリョクピエロが帰厩後初時計を出す"
    db.upsert_article(_art(1, "sanspo", title, t))                     # earlier copy
    db.upsert_article(_art(2, "netkeiba", title, t + timedelta(minutes=5)))
    db.upsert_article(_art(3, "sanspo", "サンスポだけの独自記事です", t))
    db.upsert_article(_art(4, "old", "停止中ソースの古い記事です", t))

    written, _, _ = run_digest_update(
        app, db, days=None, start_date="2026-09-24", end_date="2026-09-24",
        dedupe_first=True,
    )
    text = written[0][0].read_text(encoding="utf-8")
    assert "https://netkeiba.example.com/2" in text  # story survives via netkeiba
    assert "sanspo.example.com" not in text
    assert "停止中ソース" not in text

    # The crawl-only article stays in the DB for topic/search.
    arts = db.find_articles_by_keywords(["サンスポだけ"])
    assert [a.source_key for a in arts] == ["sanspo"]


def test_run_dedupe_marks_crawl_only_copy(tmp_path: Path):
    db = Database(tmp_path / "d.db")
    db.upsert_source(_src("netkeiba"))
    db.upsert_source(_src("sanspo", digest=False))
    t = datetime(2026, 9, 24, 12, 0)
    title = "ジュウリョクピエロが帰厩後初時計を出す"
    a, _, _ = db.upsert_article(_art(1, "sanspo", title, t))
    b, _, _ = db.upsert_article(_art(2, "netkeiba", title, t + timedelta(minutes=5)))

    run_dedupe(db, t - timedelta(days=1), t + timedelta(days=1), dry_run=False,
               secondary_sources={"sanspo"})
    rows = {x.source_key: x for x in db.get_articles_in_range(t - timedelta(days=1),
                                                             t + timedelta(days=1))}
    assert rows["sanspo"].duplicate_of_id == b.id
    assert rows["netkeiba"].duplicate_of_id is None


def test_pending_articles_can_exclude_sources(tmp_path: Path):
    db = Database(tmp_path / "e.db")
    db.upsert_source(_src("netkeiba"))
    db.upsert_source(_src("sanspo", digest=False))
    now = datetime.now() - timedelta(hours=1)
    db.upsert_article(_art(1, "netkeiba", "記事ネット", now))
    db.upsert_article(_art(2, "sanspo", "記事サンスポ", now))

    assert len(db.get_pending_articles(days=2)) == 2
    keys = [a.source_key for a in db.get_pending_articles(days=2, exclude_source_keys=["sanspo"])]
    assert keys == ["netkeiba"]
