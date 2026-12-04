"""Tests for the name suggestion (もしかして) feature."""

import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from news_crawler.cli import main
from news_crawler.config import load_config
from news_crawler.database import Database
from news_crawler.models import Article, FetchMethod, SourceConfig
from news_crawler.name_suggest import (
    NameDictError,
    NameEntry,
    fetch_names_from_pckeiba,
    load_name_dict,
    normalize_loose,
    save_name_dict,
    strip_honorific,
    suggest_names,
)


def _art(n: int, **kw) -> Article:
    base = dict(
        source_key="netkeiba",
        url=f"https://example.com/{n}",
        normalized_url=f"https://example.com/{n}",
        title=f"記事{n}",
        summary="",
        content="",
        published_at=datetime(2026, 11, 30, 15, 0),
        fetched_at=datetime(2026, 11, 30, 16, 0),
        category="keiba",
    )
    base.update(kw)
    return Article(**base)


def _src(key: str, name: str) -> SourceConfig:
    return SourceConfig(
        key=key, name=name, category="keiba", fetch_method=FetchMethod.RSS,
        base_url=f"https://{key}.example.com",
    )


def _entries() -> list[NameEntry]:
    return [
        NameEntry("horse", "デビットバローズ"),
        NameEntry("horse", "ジュウリョクピエロ"),
        NameEntry("jockey", "池添謙一"),
        NameEntry("jockey", "岩田望来"),
        NameEntry("trainer", "上村洋行"),
    ]


def test_normalize_loose_kana_width_dakuten():
    assert normalize_loose("デビッドバローズ") == normalize_loose("デビットバローズ")
    assert normalize_loose("でびっとばろーず") == normalize_loose("デビットバローズ")
    assert normalize_loose("ﾃﾞﾋﾞｯﾄﾊﾞﾛｰｽﾞ") == normalize_loose("デビットバローズ")
    assert normalize_loose("岩田望來") == normalize_loose("岩田望来")
    # Inner whitespace / ・ are ignored.
    assert normalize_loose("池添　謙一") == normalize_loose("池添謙一")


def test_strip_honorific():
    assert strip_honorific("上村師") == "上村"
    assert strip_honorific("池添騎手") == "池添"
    assert strip_honorific("矢作調教師") == "矢作"
    assert strip_honorific("デビットバローズ") == "デビットバローズ"


def test_suggest_loose_exact_first():
    out = suggest_names("デビッドバローズ", _entries())
    assert out
    first = out[0]
    assert first.name == "デビットバローズ"
    assert first.loose_exact is True
    assert first.score == 1.0


def test_suggest_exact_correct_name_returns_empty():
    assert suggest_names("デビットバローズ", _entries()) == []


def test_suggest_honorific_prefix():
    out = suggest_names("上村師", _entries())
    assert any(s.name == "上村洋行" and s.kind == "trainer" for s in out)


def test_suggest_unrelated_returns_empty():
    assert suggest_names("全無関係語句", _entries()) == []


def test_fetch_names_from_pckeiba(monkeypatch: pytest.MonkeyPatch):
    def fake_run(cmd, capture_output, text, check):
        sql = cmd[-1]
        if "jvd_um" in sql:
            out = "デビットバローズ　　\n\n"
        elif "jvd_ks" in sql:
            out = "池添　謙一　　\n池添　謙一　　\n"
        else:
            out = "上村　洋行\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    entries = fetch_names_from_pckeiba("postgresql://example/db")
    assert ("horse", "デビットバローズ") in {(e.kind, e.name) for e in entries}
    # Inner full-width space removed and duplicates collapsed.
    jockeys = [e.name for e in entries if e.kind == "jockey"]
    assert jockeys == ["池添謙一"]
    assert ("trainer", "上村洋行") in {(e.kind, e.name) for e in entries}


def test_fetch_names_error_raises_namedict_error(monkeypatch: pytest.MonkeyPatch):
    def fake_run(cmd, capture_output, text, check):
        raise subprocess.CalledProcessError(2, cmd, stderr="connection refused")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(NameDictError):
        fetch_names_from_pckeiba("postgresql://example/db")

    def fake_missing(cmd, capture_output, text, check):
        raise FileNotFoundError("psql")

    monkeypatch.setattr(subprocess, "run", fake_missing)
    with pytest.raises(NameDictError):
        fetch_names_from_pckeiba("postgresql://example/db")


def test_save_load_roundtrip(tmp_path: Path):
    path = tmp_path / "name_dict.tsv"
    entries = _entries()
    save_name_dict(path, entries)
    assert load_name_dict(path) == entries
    assert load_name_dict(tmp_path / "missing.tsv") == []


def _make_cfg(tmp_path: Path, with_dict: bool = True) -> Path:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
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
    db.upsert_article(_art(1, title="デビットバローズが連覇"))
    if with_dict:
        save_name_dict(tmp_path / "name_dict.tsv", _entries())
    return cfg_dir


def test_cli_search_zero_hit_shows_suggestion(tmp_path: Path):
    cfg_dir = _make_cfg(tmp_path)
    runner = CliRunner()
    res = runner.invoke(main, ["search", "デビッドバローズ", "--config-dir", str(cfg_dir)])
    assert res.exit_code == 0, res.output
    assert "No articles found" in res.output
    assert "もしかして: デビットバローズ" in res.output
    assert "記事 1 件" in res.output


def test_cli_search_zero_hit_dict_missing_shows_hint(tmp_path: Path):
    cfg_dir = _make_cfg(tmp_path, with_dict=False)
    runner = CliRunner()
    res = runner.invoke(main, ["search", "デビッドバローズ", "--config-dir", str(cfg_dir)])
    assert res.exit_code == 0, res.output
    assert "names-sync" in res.output
    assert "もしかして" not in res.output


def test_cli_topic_zero_hit_shows_suggestion(tmp_path: Path):
    cfg_dir = _make_cfg(tmp_path)
    runner = CliRunner()
    res = runner.invoke(
        main, ["topic", "鳴尾記念", "デビッドバローズ", "--match-all", "--config-dir", str(cfg_dir)]
    )
    assert res.exit_code == 0, res.output
    assert "もしかして: デビットバローズ" in res.output


def test_cli_suggest_name(tmp_path: Path):
    cfg_dir = _make_cfg(tmp_path)
    runner = CliRunner()
    res = runner.invoke(main, ["suggest-name", "デビッドバローズ", "--config-dir", str(cfg_dir)])
    assert res.exit_code == 0, res.output
    assert "デビットバローズ" in res.output
    assert "score 1.00" in res.output
