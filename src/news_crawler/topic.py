"""Keyword topic timeline: every article mentioning a keyword, oldest first.

Feeds an LLM (or a human) that writes a summary of one horse / jockey / race across
weeks, so the extraction itself is deterministic and exhaustive.
"""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime

import yaml

from news_crawler.database import Database
from news_crawler.digest import _WEEKDAY_NAMES_JA, _clock, _one_line, article_date
from news_crawler.models import Article


@dataclass
class TopicItem:
    """One story: the earliest article plus same-headline copies from other outlets."""

    primary: Article
    others: list[Article] = field(default_factory=list)

    @property
    def articles(self) -> list[Article]:
        return [self.primary, *self.others]


def find_topic_articles(
    db: Database,
    keywords: list[str],
    *,
    start: date | None = None,
    end: date | None = None,
    in_content: bool = False,
    include_duplicates: bool = False,
    match_all: bool = False,
) -> list[Article]:
    """Matching articles within [start, end] (inclusive, by digest date), oldest first."""
    arts = db.find_articles_by_keywords(
        keywords,
        in_content=in_content,
        exclude_duplicates=not include_duplicates,
        match_all=match_all,
    )
    picked = [
        a
        for a in arts
        if (start is None or article_date(a) >= start) and (end is None or article_date(a) <= end)
    ]
    return sorted(picked, key=lambda a: (article_date(a), _clock(a), a.id or 0))


def _story_key(article: Article) -> str:
    """Headline key that ignores width, spacing and punctuation (〜 vs ～, ! vs ！)."""
    title = unicodedata.normalize("NFKC", article.title_ja or article.title)
    return re.sub(r"[\W_]+", "", title)


def collapse_same_story(articles: list[Article]) -> list[TopicItem]:
    """Merge articles with the same headline (cross-outlet copies) into one item.

    ``articles`` must be oldest first; the earliest copy leads each item.
    """
    items: list[TopicItem] = []
    by_key: dict[str, TopicItem] = {}
    for a in articles:
        key = _story_key(a)
        if key and key in by_key:
            by_key[key].others.append(a)
            continue
        item = TopicItem(primary=a)
        items.append(item)
        if key:
            by_key[key] = item
    return items


def _best_summary(item: TopicItem) -> str:
    """Prefer an AI (Japanese) summary; otherwise the longest original summary."""
    ai = [a.summary_ja for a in item.articles if a.ai_status == "completed" and a.summary_ja]
    if ai:
        return _one_line(ai[0])
    originals = sorted((a.summary for a in item.articles if a.summary), key=len, reverse=True)
    return _one_line(originals[0]) if originals else ""


def render_topic(
    keywords: list[str],
    items: list[TopicItem],
    source_names: dict[str, str],
    *,
    start: date | None = None,
    end: date | None = None,
    generated_at: datetime | None = None,
    match_all: bool = False,
) -> str:
    """Markdown timeline grouped by day (oldest first)."""
    all_arts = [a for it in items for a in it.articles]
    days = [article_date(it.primary) for it in items]
    first = start or (min(days) if days else None)
    last = end or (max(days) if days else None)
    joiner = " × " if match_all else " / "
    meta = {
        "title": f"ニュースまとめ: {joiner.join(keywords)}",
        "tags": ["news", "topic"],
        "keywords": list(keywords),
        "match": "all" if match_all else "any",
        "period_start": first.isoformat() if first else None,
        "period_end": last.isoformat() if last else None,
        "article_count": len(all_arts),
        "story_count": len(items),
        "generated_at": (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M"),
    }
    lines = ["---", yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).rstrip(), "---", ""]
    lines.append(f"# ニュースまとめ: {joiner.join(keywords)}")
    lines.append("")
    lines.append(
        f"{meta['period_start']} 〜 {meta['period_end']}・{len(items)} 件"
        f"（記事 {len(all_arts)} 本、同一見出しは1件にまとめた）"
    )
    lines.append("")

    by_day: dict[date, list[TopicItem]] = defaultdict(list)
    for it in items:
        by_day[article_date(it.primary)].append(it)

    for day in sorted(by_day):
        lines.append(f"## {day.isoformat()}（{_WEEKDAY_NAMES_JA[day.weekday()]}）")
        lines.append("")
        for it in by_day[day]:
            a = it.primary
            title = _one_line(a.title_ja or a.title)
            src = source_names.get(a.source_key, a.source_key)
            line = f"- **{_clock(a)}** [{title}]({a.url}) — {src}"
            if it.others:
                extra = ", ".join(
                    f"[{source_names.get(o.source_key, o.source_key)}]({o.url})"
                    for o in it.others
                )
                line += f"（他: {extra}）"
            lines.append(line)
            summary = _best_summary(it)
            if summary:
                lines.append(f"  - {summary}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
