"""Name suggestion (もしかして) for horse / jockey / trainer names.

The name master comes from the PC-KEIBA PostgreSQL database, snapshotted to a
local TSV by ``news-crawler names-sync`` so that search itself never needs
PostgreSQL. Suggestions are only ever printed — the query is never rewritten.
"""

import subprocess
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

KIND_LABELS = {"horse": "馬", "jockey": "騎手", "trainer": "調教師"}

# Old / variant kanji seen in horse and person names -> the common form.
KANJI_VARIANTS = {
    "來": "来",
    "﨑": "崎",
    "髙": "高",
    "邊": "辺",
    "邉": "辺",
    "澤": "沢",
    "濱": "浜",
    "嶋": "島",
}

_SMALL_KANA = str.maketrans(
    "ァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎ",
    "アイウエオツヤユヨワカケアイウエオツヤユヨワ",
)
_HIRA_TO_KATA = str.maketrans(
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
    "がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽ",
    "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲン"
    "ガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポ",
)
_KANJI_TRANS = str.maketrans(KANJI_VARIANTS)

_REMOVE_CHARS = frozenset(" \t\u3000\r\n・ー-")


class NameDictError(Exception):
    """Fetching or loading the name dictionary failed."""


@lru_cache(maxsize=300_000)
def normalize_loose(s: str) -> str:
    """Loose comparison key: width/whitespace/・/ー/- insensitive, small kana and
    dakuten folded, hiragana as katakana, variant kanji unified."""
    s = unicodedata.normalize("NFKC", s)
    s = "".join(c for c in s if c not in _REMOVE_CHARS)
    s = s.translate(_HIRA_TO_KATA).translate(_SMALL_KANA)
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if c not in "゙゚")
    s = unicodedata.normalize("NFC", s)
    return s.translate(_KANJI_TRANS)


def strip_honorific(q: str) -> str:
    """Drop one trailing role suffix (上村師 -> 上村)."""
    for suffix in ("調教師", "騎手", "助手", "厩舎", "師"):
        if q.endswith(suffix) and len(q) > len(suffix):
            return q[: -len(suffix)]
    return q


@dataclass(frozen=True)
class NameEntry:
    kind: str  # "horse" | "jockey" | "trainer"
    name: str

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


_PCKEIBA_QUERIES = {
    "horse": "SELECT bamei FROM jvd_um",
    "jockey": "SELECT kishumei FROM jvd_ks UNION SELECT kishumei_ryakusho FROM jvd_ks",
    "trainer": "SELECT chokyoshimei FROM jvd_ch UNION SELECT chokyoshimei_ryakusho FROM jvd_ch",
}


def _clean_db_name(line: str) -> str:
    """DB values are padded with full-width spaces and may contain inner U+3000."""
    return "".join(c for c in line if c not in " \t\u3000\r\n")


def fetch_names_from_pckeiba(dsn: str) -> list[NameEntry]:
    """Fetch horse/jockey/trainer names via psql (no extra Python deps)."""
    entries: dict[tuple[str, str], None] = {}
    for kind, sql in _PCKEIBA_QUERIES.items():
        cmd = ["psql", dsn, "-At", "-c", sql]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        except FileNotFoundError as e:
            raise NameDictError(
                "psql コマンドが見つかりません。PostgreSQL クライアントをインストールしてください"
            ) from e
        except subprocess.CalledProcessError as e:
            raise NameDictError(
                f"pckeiba からの名前取得に失敗しました ({kind}): {e.stderr.strip()}"
            ) from e
        for line in result.stdout.splitlines():
            name = _clean_db_name(line)
            if name:
                entries[(kind, name)] = None
    return sorted(
        (NameEntry(kind, name) for kind, name in entries),
        key=lambda e: (e.kind, e.name),
    )


def save_name_dict(path: Path, entries: list[NameEntry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["kind\tname"] + [f"{e.kind}\t{e.name}" for e in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_name_dict(path: Path) -> list[NameEntry]:
    """TSV ``kind\\tname`` with one header line. Missing file -> []."""
    path = Path(path)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        kind, _, name = line.partition("\t")
        if kind and name:
            entries.append(NameEntry(kind.strip(), name.strip()))
    return entries


def default_name_dict_path(database_path: str | Path) -> Path:
    """data/name_dict.tsv next to the SQLite database (data/ is gitignored)."""
    return Path(database_path).with_name("name_dict.tsv")


@dataclass
class Suggestion:
    kind: str
    name: str
    score: float
    loose_exact: bool

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)


def suggest_names(
    query: str,
    entries: list[NameEntry],
    *,
    limit: int = 5,
    min_ratio: float = 0.75,
) -> list[Suggestion]:
    """Suggest canonical names for a possibly misspelled query.

    Empty when the query is already a correct (exactly matching) name.
    Loose equality (kana/dakuten/width insensitive) scores 1.0; otherwise
    difflib similarity with a length prefilter; a loose-key prefix match
    (上村 -> 上村洋行) scores 0.8.
    """
    q = strip_honorific(
        "".join(c for c in unicodedata.normalize("NFKC", query) if c not in " \t\u3000\r\n")
    )
    if not q:
        return []
    names = {e.name for e in entries}
    if q in names:
        return []

    lq = normalize_loose(q)
    prefix_ok = len(lq) >= 2
    out: dict[tuple[str, str], Suggestion] = {}
    for e in entries:
        if abs(len(e.name) - len(q)) > 3 and not (prefix_ok and len(e.name) >= len(lq)):
            continue
        lk = normalize_loose(e.name)
        if lk == lq:
            key = (e.kind, e.name)
            out[key] = Suggestion(e.kind, e.name, 1.0, True)
            continue
        if prefix_ok and lk.startswith(lq):
            key = (e.kind, e.name)
            if key not in out or out[key].score < 0.8:
                out[key] = Suggestion(e.kind, e.name, 0.8, False)
            continue
        sm = SequenceMatcher(None, lq, lk)
        if sm.real_quick_ratio() < min_ratio or sm.quick_ratio() < min_ratio:
            continue
        ratio = sm.ratio()
        if ratio >= min_ratio:
            key = (e.kind, e.name)
            if key not in out or out[key].score < ratio:
                out[key] = Suggestion(e.kind, e.name, ratio, False)
    results = sorted(out.values(), key=lambda s: (not s.loose_exact, -s.score, s.name))
    return results[:limit]
