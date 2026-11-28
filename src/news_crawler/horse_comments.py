"""Horse-level pre-race comments (短評・関係者談話) from 日刊スポーツ極ウマ.

The scraper lives outside this repository (Obsidian Vault ``10_KEIBA/30_日刊極ウマ``,
``goku_uma_fetch.py``). It writes one UTF-8 CSV per race day to
``30_日刊極ウマ/短評談話/YYYYMMDD.csv``. This module imports those CSVs into a
dedicated table, ``horse_comments``, kept apart from ``articles`` so that the
news pipeline (AI enrichment, digests, TARGET race comments) is not affected.

Search uses an FTS5 trigram index over horse name, speaker, 短評, 談話 and race
name. Trigram needs at least 3 characters per term, so shorter terms fall back
to ``LIKE``.
"""

from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from news_crawler.database import Database

SOURCE_GOKU_UMA = "goku_uma"

VENUE_NAMES: dict[str, str] = {
    "01": "札幌",
    "02": "函館",
    "03": "福島",
    "04": "新潟",
    "05": "東京",
    "06": "中山",
    "07": "中京",
    "08": "京都",
    "09": "阪神",
    "10": "小倉",
}
VENUE_CODES: dict[str, str] = {name: code for code, name in VENUE_NAMES.items()}

# Columns compared to decide whether an existing row actually changed.
_CONTENT_COLUMNS = (
    "race_name",
    "horse_name",
    "goku_umacode",
    "tanpyo",
    "speaker",
    "arrow",
    "danwa",
)
_FTS_COLUMNS = ("horse_name", "speaker", "tanpyo", "danwa", "race_name")
TRIGRAM_MIN_LEN = 3

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS horse_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT '{SOURCE_GOKU_UMA}',
    race_date TEXT NOT NULL,          -- YYYY-MM-DD
    venue_code TEXT NOT NULL,         -- JRA 2-digit code (05 = 東京)
    race_num INTEGER NOT NULL,
    umaban INTEGER NOT NULL,
    race_name TEXT NOT NULL DEFAULT '',
    horse_name TEXT NOT NULL DEFAULT '',
    goku_umacode TEXT NOT NULL DEFAULT '',  -- 極ウマ独自の馬コード (not 血統登録番号)
    tanpyo TEXT NOT NULL DEFAULT '',  -- 短評
    speaker TEXT NOT NULL DEFAULT '', -- 談話の話者 (例: 畠山師, 浜野谷助手)
    arrow TEXT NOT NULL DEFAULT '',   -- 談話の評価矢印 ↑ → ↓
    danwa TEXT NOT NULL DEFAULT '',   -- 関係者談話
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source, race_date, venue_code, race_num, umaban)
);
CREATE INDEX IF NOT EXISTS idx_horse_comments_date ON horse_comments(race_date);
CREATE INDEX IF NOT EXISTS idx_horse_comments_horse ON horse_comments(horse_name);
CREATE INDEX IF NOT EXISTS idx_horse_comments_speaker ON horse_comments(speaker);

CREATE VIRTUAL TABLE IF NOT EXISTS horse_comments_fts USING fts5(
    {", ".join(_FTS_COLUMNS)},
    content='horse_comments',
    content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS horse_comments_ai AFTER INSERT ON horse_comments BEGIN
    INSERT INTO horse_comments_fts(rowid, {", ".join(_FTS_COLUMNS)})
    VALUES (new.id, {", ".join("new." + c for c in _FTS_COLUMNS)});
END;
CREATE TRIGGER IF NOT EXISTS horse_comments_ad AFTER DELETE ON horse_comments BEGIN
    INSERT INTO horse_comments_fts(horse_comments_fts, rowid, {", ".join(_FTS_COLUMNS)})
    VALUES ('delete', old.id, {", ".join("old." + c for c in _FTS_COLUMNS)});
END;
CREATE TRIGGER IF NOT EXISTS horse_comments_au AFTER UPDATE ON horse_comments BEGIN
    INSERT INTO horse_comments_fts(horse_comments_fts, rowid, {", ".join(_FTS_COLUMNS)})
    VALUES ('delete', old.id, {", ".join("old." + c for c in _FTS_COLUMNS)});
    INSERT INTO horse_comments_fts(rowid, {", ".join(_FTS_COLUMNS)})
    VALUES (new.id, {", ".join("new." + c for c in _FTS_COLUMNS)});
END;
"""


def ensure_schema(db: Database) -> None:
    """Create the horse_comments table, FTS index and triggers if missing."""
    with db.connection() as conn:
        conn.executescript(_SCHEMA)


@dataclass
class ImportStats:
    files: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0  # rows without any comment text, or malformed

    @property
    def total(self) -> int:
        return self.inserted + self.updated + self.unchanged


@dataclass
class HorseComment:
    race_date: str
    venue_code: str
    race_num: int
    umaban: int
    race_name: str
    horse_name: str
    goku_umacode: str
    tanpyo: str
    speaker: str
    arrow: str
    danwa: str
    source: str = SOURCE_GOKU_UMA

    @property
    def venue(self) -> str:
        return VENUE_NAMES.get(self.venue_code, self.venue_code)

    @property
    def race_label(self) -> str:
        return f"{self.race_date} {self.venue}{self.race_num}R"


def _row_to_comment(row: dict[str, str]) -> HorseComment | None:
    """Convert one scraper CSV row. Returns None for malformed rows."""
    try:
        date = row["date"].strip()
        race_date = datetime.strptime(date, "%Y%m%d").strftime("%Y-%m-%d")
        venue_code = row["jra_code"].strip().zfill(2)
        race_num = int(row["race"])
        umaban = int(row["horse"])
    except (KeyError, ValueError):
        return None
    return HorseComment(
        race_date=race_date,
        venue_code=venue_code,
        race_num=race_num,
        umaban=umaban,
        race_name=(row.get("race_name") or "").strip(),
        horse_name=(row.get("name") or "").strip(),
        goku_umacode=(row.get("umacode") or "").strip(),
        tanpyo=(row.get("tanpyo") or "").strip(),
        speaker=(row.get("speaker") or "").strip(),
        arrow=(row.get("arrow") or "").strip(),
        danwa=(row.get("danwa") or "").strip(),
    )


def _upsert(conn: sqlite3.Connection, c: HorseComment, now: str) -> str:
    """Insert or update one comment. Returns 'inserted' | 'updated' | 'unchanged'."""
    existing = conn.execute(
        f"SELECT id, {', '.join(_CONTENT_COLUMNS)} FROM horse_comments "
        "WHERE source = ? AND race_date = ? AND venue_code = ? AND race_num = ? AND umaban = ?",
        (c.source, c.race_date, c.venue_code, c.race_num, c.umaban),
    ).fetchone()
    values = {col: getattr(c, col) for col in _CONTENT_COLUMNS}
    if existing is None:
        conn.execute(
            f"INSERT INTO horse_comments (source, race_date, venue_code, race_num, umaban, "
            f"{', '.join(_CONTENT_COLUMNS)}, imported_at, updated_at) "
            f"VALUES (?, ?, ?, ?, ?, {', '.join('?' * len(_CONTENT_COLUMNS))}, ?, ?)",
            (c.source, c.race_date, c.venue_code, c.race_num, c.umaban,
             *values.values(), now, now),
        )
        return "inserted"
    # Keep a previously captured value when the new CSV lacks it (older CSVs had no
    # umacode / race_name columns), but otherwise let the newest scrape win.
    merged = {
        col: (values[col] or existing[col]) if col in ("goku_umacode", "race_name") else values[col]
        for col in _CONTENT_COLUMNS
    }
    if all(merged[col] == existing[col] for col in _CONTENT_COLUMNS):
        return "unchanged"
    conn.execute(
        f"UPDATE horse_comments SET {', '.join(f'{col} = ?' for col in _CONTENT_COLUMNS)}, "
        "updated_at = ? WHERE id = ?",
        (*merged.values(), now, existing["id"]),
    )
    return "updated"


def import_csv_files(db: Database, paths: list[Path], dry_run: bool = False) -> ImportStats:
    """Import scraper CSVs (UTF-8 with header). Re-importing is idempotent."""
    ensure_schema(db)
    stats = ImportStats()
    now = datetime.now().isoformat(timespec="seconds")
    with db.connection() as conn:
        for path in paths:
            stats.files += 1
            with path.open(encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    c = _row_to_comment(row)
                    if c is None or not (c.tanpyo or c.danwa):
                        stats.skipped += 1
                        continue
                    result = _upsert(conn, c, now)
                    setattr(stats, result, getattr(stats, result) + 1)
        if dry_run:
            conn.rollback()
    return stats


def resolve_csv_paths(
    directory: Path,
    dates: list[str] | None = None,
) -> list[Path]:
    """CSV files to import: given YYYYMMDD dates, or every YYYYMMDD.csv in the directory."""
    if dates:
        return [directory / f"{d}.csv" for d in dates]
    return sorted(p for p in directory.glob("[0-9]" * 8 + ".csv") if p.is_file())


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def search_comments(
    db: Database,
    query: str = "",
    *,
    horse: str | None = None,
    speaker: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    venue: str | None = None,
    limit: int = 50,
) -> list[HorseComment]:
    """Search comments. All given conditions are ANDed; results newest first.

    ``query`` is split on whitespace; every term must appear in horse name,
    speaker, 短評, 談話 or race name. ``horse`` / ``speaker`` are substring filters.
    ``venue`` accepts a name (東京) or a JRA code (05).
    """
    ensure_schema(db)
    terms = [t for t in query.split() if t]
    where: list[str] = []
    params: list[object] = []
    join = ""

    fts_terms = [t for t in terms if len(t) >= TRIGRAM_MIN_LEN]
    like_terms = [t for t in terms if len(t) < TRIGRAM_MIN_LEN]
    if fts_terms:
        join = "JOIN horse_comments_fts f ON f.rowid = c.id"
        where.append("horse_comments_fts MATCH ?")
        params.append(" AND ".join(_fts_phrase(t) for t in fts_terms))
    for t in like_terms:
        where.append("(" + " OR ".join(f"c.{col} LIKE ?" for col in _FTS_COLUMNS) + ")")
        params.extend([f"%{t}%"] * len(_FTS_COLUMNS))
    if horse:
        where.append("c.horse_name LIKE ?")
        params.append(f"%{horse}%")
    if speaker:
        where.append("c.speaker LIKE ?")
        params.append(f"%{speaker}%")
    if date_from:
        where.append("c.race_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("c.race_date <= ?")
        params.append(date_to)
    if venue:
        where.append("c.venue_code = ?")
        params.append(VENUE_CODES.get(venue, venue.zfill(2)))

    sql = (
        "SELECT c.* FROM horse_comments c "
        f"{join} "
        f"{'WHERE ' + ' AND '.join(where) if where else ''} "
        "ORDER BY c.race_date DESC, c.venue_code, c.race_num, c.umaban LIMIT ?"
    )
    params.append(limit)
    with db.connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        HorseComment(
            race_date=r["race_date"],
            venue_code=r["venue_code"],
            race_num=r["race_num"],
            umaban=r["umaban"],
            race_name=r["race_name"],
            horse_name=r["horse_name"],
            goku_umacode=r["goku_umacode"],
            tanpyo=r["tanpyo"],
            speaker=r["speaker"],
            arrow=r["arrow"],
            danwa=r["danwa"],
            source=r["source"],
        )
        for r in rows
    ]


def comment_stats(db: Database) -> dict[str, object]:
    """Row count and date range, for status output."""
    ensure_schema(db)
    with db.connection() as conn:
        r = conn.execute(
            "SELECT COUNT(*) AS n, MIN(race_date) AS first, MAX(race_date) AS last, "
            "SUM(danwa != '') AS with_danwa FROM horse_comments"
        ).fetchone()
    return {
        "rows": r["n"],
        "with_danwa": r["with_danwa"] or 0,
        "first": r["first"],
        "last": r["last"],
    }
