"""Tests for horse_comments (極ウマ 短評・関係者談話)."""

import csv
from pathlib import Path

import pytest
from click.testing import CliRunner

from news_crawler.cli import main
from news_crawler.database import Database
from news_crawler.horse_comments import (
    import_csv_files,
    resolve_csv_paths,
    search_comments,
)

FIELDS = [
    "date", "jra_code", "race", "race_name", "horse", "name", "umacode",
    "tanpyo", "speaker", "arrow", "danwa",
]

ROWS_1129 = [
    {"date": "20261129", "jra_code": "05", "race": "11", "race_name": "ウェルカムＳ",
     "horse": "12", "name": "ピンキープロミス", "umacode": "0000417515",
     "tanpyo": "着あれば", "speaker": "畠山師", "arrow": "→",
     "danwa": "直線では一瞬おっと思うところがあってまずまずの内容。前進に期待"},
    {"date": "20261129", "jra_code": "05", "race": "11", "race_name": "ウェルカムＳ",
     "horse": "1", "name": "ローベルクランツ", "umacode": "0000446287",
     "tanpyo": "調子上昇", "speaker": "小林師", "arrow": "↑",
     "danwa": "前走を使ってすごく具合は良くなっていますし、落ち着いて臨めたら"},
    {"date": "20261129", "jra_code": "08", "race": "1", "race_name": "２歳未勝利",
     "horse": "3", "name": "リアルメッセージ", "umacode": "",
     "tanpyo": "1800でも", "speaker": "", "arrow": "", "danwa": ""},
    # no comment text at all -> skipped
    {"date": "20261129", "jra_code": "08", "race": "1", "race_name": "２歳未勝利",
     "horse": "4", "name": "エコロルーク", "umacode": "",
     "tanpyo": "", "speaker": "", "arrow": "", "danwa": ""},
]
# Older CSV format (before umacode / race_name columns were added)
ROWS_1206_OLD = [
    {"date": "20261206", "jra_code": "05", "race": "9", "horse": "5",
     "name": "ピンキープロミス", "tanpyo": "叩き良化", "speaker": "畠山師", "arrow": "↑",
     "danwa": "叩いて上向き。距離も合う"},
]


def _write_csv(path: Path, rows: list[dict], fields: list[str] = FIELDS) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


@pytest.fixture
def csv_dir(tmp_path: Path) -> Path:
    d = tmp_path / "短評談話"
    d.mkdir()
    _write_csv(d / "20261129.csv", ROWS_1129)
    _write_csv(d / "20261206.csv", ROWS_1206_OLD,
               ["date", "jra_code", "race", "horse", "name", "tanpyo", "speaker", "arrow", "danwa"])
    (d / "notes.csv").write_text("ignored", encoding="utf-8")  # not YYYYMMDD.csv
    return d


def test_resolve_csv_paths(csv_dir: Path):
    assert [p.name for p in resolve_csv_paths(csv_dir)] == ["20261129.csv", "20261206.csv"]
    assert [p.name for p in resolve_csv_paths(csv_dir, ["20261206"])] == ["20261206.csv"]


def test_import_is_idempotent_and_updates(temp_db: Database, csv_dir: Path):
    paths = resolve_csv_paths(csv_dir)
    s1 = import_csv_files(temp_db, paths)
    assert (s1.inserted, s1.updated, s1.unchanged, s1.skipped) == (4, 0, 0, 1)

    s2 = import_csv_files(temp_db, paths)
    assert (s2.inserted, s2.updated, s2.unchanged) == (0, 0, 4)

    # A re-scrape changes one 談話 -> one update, FTS follows the new text
    rows = [dict(r) for r in ROWS_1129]
    rows[0]["danwa"] = "追い切りは抜群。勝ち負けになる"
    _write_csv(csv_dir / "20261129.csv", rows)
    s3 = import_csv_files(temp_db, resolve_csv_paths(csv_dir, ["20261129"]))
    assert (s3.inserted, s3.updated, s3.unchanged) == (0, 1, 2)
    assert [c.umaban for c in search_comments(temp_db, "勝ち負け")] == [12]
    assert search_comments(temp_db, "前進に期待") == []


def test_dry_run_writes_nothing(temp_db: Database, csv_dir: Path):
    stats = import_csv_files(temp_db, resolve_csv_paths(csv_dir), dry_run=True)
    assert stats.inserted == 4
    assert search_comments(temp_db, horse="ピンキー") == []


def test_search_fulltext_and_filters(temp_db: Database, csv_dir: Path):
    import_csv_files(temp_db, resolve_csv_paths(csv_dir))

    # Horse history, newest first, across old/new CSV formats
    hist = search_comments(temp_db, "ピンキープロミス")
    assert [(c.race_date, c.race_num) for c in hist] == [("2026-12-06", 9), ("2026-11-29", 11)]
    assert hist[1].race_name == "ウェルカムＳ" and hist[1].goku_umacode == "0000417515"
    assert hist[0].race_name == "" and hist[0].venue == "東京"

    # Multiple terms are ANDed
    assert [c.umaban for c in search_comments(temp_db, "具合 落ち着いて")] == [1]
    # Short (<3 chars) terms fall back to LIKE
    assert {c.horse_name for c in search_comments(temp_db, "叩き")} == {"ピンキープロミス"}
    # Filters
    assert len(search_comments(temp_db, speaker="畠山師")) == 2
    assert len(search_comments(temp_db, speaker="畠山師", date_from="2026-12-01")) == 1
    assert [c.horse_name for c in search_comments(temp_db, venue="京都")] == ["リアルメッセージ"]
    assert [c.horse_name for c in search_comments(temp_db, venue="08")] == ["リアルメッセージ"]
    assert len(search_comments(temp_db, "ウェルカム")) == 2  # race name is indexed


def test_reimport_keeps_umacode_when_new_csv_lacks_it(temp_db: Database, csv_dir: Path):
    import_csv_files(temp_db, resolve_csv_paths(csv_dir, ["20261129"]))
    _write_csv(csv_dir / "20261129.csv", ROWS_1129,
               ["date", "jra_code", "race", "horse", "name", "tanpyo", "speaker", "arrow", "danwa"])
    s = import_csv_files(temp_db, resolve_csv_paths(csv_dir, ["20261129"]))
    assert s.updated == 0
    assert search_comments(temp_db, horse="ローベル")[0].goku_umacode == "0000446287"


def test_cli_import_and_search(tmp_path: Path, csv_dir: Path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "crawler.yaml").write_text(
        f'crawler:\n  database_path: "{tmp_path / "db.sqlite"}"\n'
        f'report:\n  output_dir: "{tmp_path / "10_News_crawl"}"\n',
        encoding="utf-8",
    )
    (cfg / "sources.yaml").write_text("sources: {}\n", encoding="utf-8")
    runner = CliRunner()

    res = runner.invoke(main, ["import-goku-comments", "--dir", str(csv_dir),
                               "--config-dir", str(cfg)])
    assert res.exit_code == 0, res.output
    assert "Inserted: 4" in res.output

    res = runner.invoke(main, ["search-comments", "--speaker", "畠山師",
                               "--config-dir", str(cfg)])
    assert res.exit_code == 0, res.output
    assert "ピンキープロミス" in res.output

    res = runner.invoke(main, ["search-comments", "--config-dir", str(cfg)])
    assert res.exit_code == 1

    res = runner.invoke(main, ["import-goku-comments", "--dir", str(csv_dir), "-d", "20991231",
                               "--config-dir", str(cfg)])
    assert res.exit_code == 1
