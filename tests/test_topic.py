"""Tests for the keyword topic timeline (``news-crawler topic``)."""

from datetime import date, datetime
from pathlib import Path

from click.testing import CliRunner

from news_crawler.cli import main
from news_crawler.config import load_config
from news_crawler.database import Database
from news_crawler.models import Article, FetchMethod, SourceConfig
from news_crawler.topic import collapse_same_story, find_topic_articles, render_topic


def _src(key: str, name: str) -> SourceConfig:
    return SourceConfig(
        key=key, name=name, category="keiba", fetch_method=FetchMethod.RSS,
        base_url=f"https://{key}.example.com",
    )


def _art(n: int, **kw) -> Article:
    base = dict(
        source_key="netkeiba",
        url=f"https://example.com/{n}",
        normalized_url=f"https://example.com/{n}",
        title=f"記事{n}",
        summary="",
        content="",
        published_at=datetime(2026, 9, 26, 15, 0),
        fetched_at=datetime(2026, 9, 26, 16, 0),
        category="keiba",
    )
    base.update(kw)
    return Article(**base)


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    db.upsert_source(_src("netkeiba", "netkeiba"))
    db.upsert_source(_src("sponichi", "スポニチ"))
    return db


def _ids(arts: list[Article]) -> list[str]:
    return [a.url.rsplit("/", 1)[1] for a in arts]


def test_matches_title_and_summary_only_mentions(tmp_path: Path):
    """Articles mentioning the keyword only in the summary must not be dropped."""
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="ジュウリョクピエロが初時計"))
    db.upsert_article(
        _art(2, title="秋華賞の調子偏差値", summary="オークス馬ジュウリョクピエロは回避")
    )
    db.upsert_article(_art(3, title="別の話題", summary="関係なし"))

    arts = find_topic_articles(db, ["ジュウリョクピエロ"])
    assert sorted(_ids(arts)) == ["1", "2"]


def test_japanese_ai_fields_and_content_flag(tmp_path: Path):
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="orig", content="本文だけにジュウリョクピエロ"))
    a2, _, _ = db.upsert_article(_art(2, title="orig2"))
    db.save_ai_result(a2.id, "日本語題", "要約にジュウリョクピエロ", "m", "1", a2.content_hash)

    assert _ids(find_topic_articles(db, ["ジュウリョクピエロ"])) == ["2"]
    assert sorted(_ids(find_topic_articles(db, ["ジュウリョクピエロ"], in_content=True))) == [
        "1", "2",
    ]


def test_multiple_keywords_are_or(tmp_path: Path):
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="ジュウリョクピエロ"))
    db.upsert_article(_art(2, title="ピエちゃんと2ショット"))
    db.upsert_article(_art(3, title="無関係"))
    assert sorted(_ids(find_topic_articles(db, ["ジュウリョクピエロ", "ピエちゃん"]))) == ["1", "2"]


def test_period_filter_and_chronological_order(tmp_path: Path):
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="X 古い", published_at=datetime(2026, 8, 31, 23, 0)))
    db.upsert_article(_art(2, title="X 後", published_at=datetime(2026, 9, 10, 9, 0)))
    db.upsert_article(_art(3, title="X 前", published_at=datetime(2026, 9, 2, 9, 0)))
    # Bogus future date is placed on its fetch date (same rule as the digest).
    db.upsert_article(_art(
        4, title="X 誤日付", published_at=datetime(2028, 8, 9),
        fetched_at=datetime(2026, 9, 5, 10, 0),
    ))
    db.upsert_article(_art(5, title="X 範囲外", published_at=datetime(2026, 9, 11, 0, 0)))

    arts = find_topic_articles(db, ["X"], start=date(2026, 9, 1), end=date(2026, 9, 10))
    assert _ids(arts) == ["3", "4", "2"]


def test_excludes_marked_duplicates_by_default(tmp_path: Path):
    db = _db(tmp_path)
    a1, _, _ = db.upsert_article(_art(1, title="ジュウリョクピエロ 正本"))
    a2, _, _ = db.upsert_article(_art(2, title="ジュウリョクピエロ 重複", source_key="sponichi"))
    db.mark_duplicate(a2.id, a1.id, 1.0)

    assert _ids(find_topic_articles(db, ["ジュウリョクピエロ"])) == ["1"]
    assert len(find_topic_articles(db, ["ジュウリョクピエロ"], include_duplicates=True)) == 2


def test_collapse_same_story_ignores_punctuation_width():
    """netkeiba「〜!」 and sponichi「～！」 carry the same headline: one item, two sources."""
    a = _art(1, title="今村聖奈「“なんやこれ〜!“とビックリ」", summary="短い")
    b = _art(
        2, title="今村聖奈「“なんやこれ～！“とビックリ」", source_key="sponichi",
        summary="こちらの方が長い要約です",
        published_at=datetime(2026, 9, 26, 15, 9),
    )
    c = _art(3, title="別の見出し")
    items = collapse_same_story([a, b, c])
    assert len(items) == 2
    first = items[0]
    assert {x.source_key for x in [first.primary, *first.others]} == {"netkeiba", "sponichi"}
    # The earliest article leads the group.
    assert first.primary.source_key == "netkeiba"


def test_render_topic_markdown():
    a = _art(1, title="ジュウリョクピエロが初時計", summary="要約A")
    b = _art(
        2, title="ジュウリョクピエロが初時計", source_key="sponichi", summary="要約B",
        published_at=datetime(2026, 9, 26, 15, 30),
    )
    a.ai_status, a.summary_ja = "completed", "AI要約A"
    items = collapse_same_story([a, b])
    out = render_topic(
        ["ジュウリョクピエロ"], items, {"netkeiba": "netkeiba", "sponichi": "スポニチ"},
        generated_at=datetime(2026, 11, 15, 20, 0),
    )
    assert out.startswith("---\n")
    assert "keywords:\n- ジュウリョクピエロ" in out
    assert "article_count: 2" in out and "story_count: 1" in out
    assert "## 2026-09-26（土）" in out
    assert "- **15:00** [ジュウリョクピエロが初時計](https://example.com/1) — netkeiba" in out
    assert "他: [スポニチ](https://example.com/2)" in out
    assert "  - AI要約A" in out


def test_cli_topic_writes_file(tmp_path: Path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "crawler.yaml").write_text(
        f'crawler:\n  database_path: "{tmp_path / "c.db"}"\n  output_dir: "{tmp_path / "o"}"\n',
        encoding="utf-8",
    )
    (cfg_dir / "sources.yaml").write_text(
        "sources:\n  netkeiba:\n    name: netkeiba\n    category: keiba\n"
        "    fetch_method: rss\n    enabled: true\n    base_url: https://example.com\n",
        encoding="utf-8",
    )
    db = Database(load_config(cfg_dir).crawler.database_path)
    db.upsert_source(_src("netkeiba", "netkeiba"))
    db.upsert_article(_art(1, title="ジュウリョクピエロ 11着"))

    out = tmp_path / "topics" / "pierrot.md"
    runner = CliRunner()
    res = runner.invoke(main, [
        "topic", "ジュウリョクピエロ", "--since", "2026-09-01", "--until", "2026-12-31",
        "--out", str(out), "--config-dir", str(cfg_dir),
    ])
    assert res.exit_code == 0, res.output
    assert "ジュウリョクピエロ 11着" in out.read_text(encoding="utf-8")

    res = runner.invoke(main, ["topic", "存在しない馬", "--config-dir", str(cfg_dir)])
    assert res.exit_code == 0
    assert "No articles" in res.output


def test_match_all_requires_every_keyword(tmp_path: Path):
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="鳴尾記念の展望"))
    db.upsert_article(_art(2, title="デビットバローズ調教"))
    db.upsert_article(_art(3, title="鳴尾記念にデビットバローズ"))

    arts = find_topic_articles(db, ["鳴尾記念", "デビットバローズ"], match_all=True)
    assert _ids(arts) == ["3"]


def test_match_all_terms_may_match_in_different_fields(tmp_path: Path):
    db = _db(tmp_path)
    db.upsert_article(_art(1, title="鳴尾記念の展望", content="デビットバローズが出走"))

    assert find_topic_articles(db, ["鳴尾記念", "デビットバローズ"], match_all=True) == []
    arts = find_topic_articles(
        db, ["鳴尾記念", "デビットバローズ"], match_all=True, in_content=True
    )
    assert _ids(arts) == ["1"]


def test_render_topic_match_all_front_matter_and_title():
    a = _art(1, title="鳴尾記念にデビットバローズ", summary="要約")
    items = collapse_same_story([a])
    out = render_topic(
        ["鳴尾記念", "デビットバローズ"], items, {"netkeiba": "netkeiba"},
        generated_at=datetime(2026, 12, 5, 20, 0), match_all=True,
    )
    assert "match: all" in out
    assert "ニュースまとめ: 鳴尾記念 × デビットバローズ" in out

    out_any = render_topic(
        ["鳴尾記念", "デビットバローズ"], items, {"netkeiba": "netkeiba"},
        generated_at=datetime(2026, 12, 5, 20, 0),
    )
    assert "match: any" in out_any
    assert "ニュースまとめ: 鳴尾記念 / デビットバローズ" in out_any


def test_cli_topic_match_all(tmp_path: Path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "crawler.yaml").write_text(
        f'crawler:\n  database_path: "{tmp_path / "c.db"}"\n  output_dir: "{tmp_path / "o"}"\n',
        encoding="utf-8",
    )
    (cfg_dir / "sources.yaml").write_text(
        "sources:\n  netkeiba:\n    name: netkeiba\n    category: keiba\n"
        "    fetch_method: rss\n    enabled: true\n    base_url: https://example.com\n",
        encoding="utf-8",
    )
    db = Database(load_config(cfg_dir).crawler.database_path)
    db.upsert_source(_src("netkeiba", "netkeiba"))
    db.upsert_article(_art(1, title="鳴尾記念の展望"))
    db.upsert_article(_art(2, title="鳴尾記念にデビットバローズ"))

    out = tmp_path / "topic.md"
    runner = CliRunner()
    res = runner.invoke(main, [
        "topic", "鳴尾記念", "デビットバローズ", "--match-all",
        "--out", str(out), "--config-dir", str(cfg_dir),
    ])
    assert res.exit_code == 0, res.output
    text = out.read_text(encoding="utf-8")
    assert "match: all" in text
    assert "鳴尾記念 × デビットバローズ" in text
    assert "鳴尾記念の展望" not in text
    assert "鳴尾記念にデビットバローズ" in text

    res = runner.invoke(
        main, ["topic", "鳴尾記念", "存在しない馬", "--match-all", "--config-dir", str(cfg_dir)]
    )
    assert res.exit_code == 0
    assert "鳴尾記念 × 存在しない馬" in res.output
