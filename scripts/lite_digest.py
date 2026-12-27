#!/usr/bin/env python3
"""Lightweight Horizon digest: collect -> URL dedup -> AI topic dedup -> translate foreign -> group & deliver.

Unlike the default `horizon` pipeline, this script never asks the model to
classify, score or enrich full articles. It only uses the model for two cheap
tasks: grouping identical events from titles + short abstracts, and translating
foreign-language titles + short abstracts into Chinese.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from rich.console import Console

from src.ai.client import create_ai_client
from src.ai.prompting.deduplication import TOPIC_DEDUP_SYSTEM, TOPIC_DEDUP_USER
from src.ai.tokens import get_usage_snapshot
from src.ai.utils import parse_json_response
from src.cli.icons import get_icons
from src.models import ContentItem
from src.processing import deduplication
from src.scrapers.collector import SourceCollector, sub_source_label
from src.storage.manager import StorageManager

CN_TZ = timezone(timedelta(hours=8))
CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
KANA_HANGUL_RE = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")
LETTER_RE = re.compile(r"[A-Za-z\u3400-\u9fff]")
REPO_NAME_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
PLACEHOLDER_RE = re.compile(r"^(comments?|read more|continue reading|\d+ comments?|link|source)$", re.I)

TOPIC_BATCH = 80
TRANSLATE_BATCH = 15
ABSTRACT_CHARS = 320
DEDUP_ABSTRACT_CHARS = 200

TRANSLATE_SYSTEM = (
    "You are a technology news translator. Translate the given titles and short "
    "abstracts into natural, concise Simplified Chinese. Keep technical terms, "
    "product names, version numbers and proper nouns accurate. If a field is "
    "already in Chinese, keep it unchanged. Do not summarize, omit or add "
    "information. Return valid JSON only."
)
TRANSLATE_USER = """Translate every item below into Simplified Chinese. Keep the entries in the exact same order as the input.

{items}

Return a JSON object with one entry per input item, in input order:
{{"translations": [{{"title": "...", "summary": "..."}}, ...]}}

Respond with valid JSON only."""


def console_log(console: Console, message: str, style: str = "") -> None:
    console.print(message, style=style, markup=False)


def raw_abstract(item: ContentItem, limit: int = ABSTRACT_CHARS) -> str:
    """Short plain-text abstract, without sending the full article to the model."""
    text = item.content or ""
    if not text:
        text = str(item.metadata.get("summary") or item.metadata.get("description") or "")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    if PLACEHOLDER_RE.match(text.strip()):
        return ""
    return text[:limit]


def is_chinese(text: str) -> bool:
    if not text:
        return True
    # Japanese kana / Korean hangul must always be translated, even when
    # kanji makes up most of the characters.
    if KANA_HANGUL_RE.search(text):
        return False
    letters = LETTER_RE.findall(text)
    if not letters:
        return True
    return len(CJK_RE.findall(text)) / len(letters) > 0.25


def format_topic_items(items: list[ContentItem], abstracts: dict[int, str]) -> str:
    """Feed the original dedup prompt with raw titles + short abstracts."""
    lines = []
    for i, item in enumerate(items):
        lines.append(f"[{i}] {item.title}\n    Summary: {abstracts[i][:DEDUP_ABSTRACT_CHARS]}")
    return "\n\n".join(lines)


def _clusters(groups: object, size: int) -> list[list[int]]:
    """Validate model index groups and join overlapping ones transitively."""
    if not isinstance(groups, list):
        return []
    parent = list(range(size))

    def find(idx: int) -> int:
        root = idx
        while parent[root] != root:
            root = parent[root]
        while parent[idx] != idx:
            parent[idx], idx = root, parent[idx]
        return root

    grouped: set[int] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        members = sorted({
            idx for idx in group
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < size
        })
        if len(members) < 2:
            continue
        grouped.update(members)
        for idx in members[1:]:
            parent[find(members[0])] = find(idx)

    buckets: dict[int, list[int]] = defaultdict(list)
    for idx in sorted(grouped):
        buckets[find(idx)].append(idx)
    return list(buckets.values())


async def ai_topic_dedup(
    items: list[ContentItem],
    abstracts: dict[int, str],
    client: Any,
    console: Console,
) -> tuple[list[ContentItem], dict[int, str], int]:
    """Merge exact same-event items using a cheap title+abstract prompt."""
    if len(items) < 2:
        return items, abstracts, 0

    kept: list[ContentItem] = []
    kept_abstracts: dict[int, str] = {}
    removed = 0

    for start in range(0, len(items), TOPIC_BATCH):
        batch = items[start:start + TOPIC_BATCH]
        batch_abs = {i: abstracts[start + i] for i in range(len(batch))}
        try:
            response = await client.complete(
                system=TOPIC_DEDUP_SYSTEM,
                user=TOPIC_DEDUP_USER.format(items=format_topic_items(batch, batch_abs)),
            )
            result = parse_json_response(response)
            groups = result.get("duplicates") if result else None
        except Exception as exc:
            console_log(console, f"  dedup: AI call failed ({exc}), keeping batch", "yellow")
            groups = None

        clusters = _clusters(groups, len(batch))
        dropped: set[int] = set()
        cluster_abstract: dict[int, str] = {}
        for members in clusters:
            primary = members[0]
            # Prefer the longest abstract in the cluster; record all source labels.
            best = max(members, key=lambda idx: len(batch_abs[idx]))
            cluster_abstract[primary] = batch_abs[best]
            sources = []
            for idx in members:
                label = sub_source_label(batch[idx])
                if label not in sources:
                    sources.append(label)
            batch[primary].metadata["merged_sources"] = sources
            for idx in members[1:]:
                dropped.add(idx)
                removed += 1

        for i, item in enumerate(batch):
            if i in dropped:
                continue
            kept_abstracts[len(kept)] = cluster_abstract.get(i, batch_abs[i])
            kept.append(item)

    return kept, kept_abstracts, removed


async def translate_foreign(
    items: list[ContentItem],
    abstracts: dict[int, str],
    client: Any,
    console: Console,
) -> tuple[list[dict[str, str]], int]:
    """Translate only non-Chinese titles + short abstracts; never send full text."""
    translated: dict[int, dict[str, str]] = {}
    todo: list[int] = []

    for i, item in enumerate(items):
        abstract = abstracts.get(i, "")
        title = item.title.strip()
        # Pure "owner/repo" identifiers are not prose and should stay as-is.
        is_repo_name = bool(REPO_NAME_RE.match(title)) and not KANA_HANGUL_RE.search(title)
        if is_repo_name or (is_chinese(title) and is_chinese(abstract)):
            translated[i] = {"title": title, "summary": abstract}
        else:
            todo.append(i)

    console_log(console, f"🌐 Translating {len(todo)} foreign items (Chinese items skipped)")

    for start in range(0, len(todo), TRANSLATE_BATCH):
        batch_idx = todo[start:start + TRANSLATE_BATCH]
        lines = []
        for pos, i in enumerate(batch_idx):
            lines.append(f"[{pos}] Title: {items[i].title}\n    Summary: {abstracts.get(i, '')[:ABSTRACT_CHARS]}")
        try:
            response = await client.complete(
                system=TRANSLATE_SYSTEM,
                user=TRANSLATE_USER.format(items="\n\n".join(lines)),
                temperature=0.1,
                max_tokens=8192,
            )
            result = parse_json_response(response)
            entries = result.get("translations") if result else None
        except Exception as exc:
            console_log(console, f"  translate: AI call failed ({exc}), keeping originals", "yellow")
            entries = None

        mapped: dict[int, dict[str, str]] = {}
        if isinstance(entries, list):
            for pos, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                # Models may return 0-based batch indices, global indices, or no
                # index at all. Prefer an explicit index, fall back to position.
                idx = entry.get("i", entry.get("index", entry.get("idx")))
                if isinstance(idx, int) and not isinstance(idx, bool) and idx in batch_idx:
                    target = idx
                elif pos < len(batch_idx):
                    target = batch_idx[pos]
                else:
                    continue
                title = str(entry.get("title") or entry.get("translated_title") or "").strip()
                summary = str(entry.get("summary") or entry.get("translated_summary") or "").strip()
                if title:
                    mapped[target] = {"title": title, "summary": summary}

        for i in batch_idx:
            translated[i] = mapped.get(i, {"title": items[i].title, "summary": abstracts.get(i, "")})
        console_log(console, f"  translate: {len(mapped)}/{len(batch_idx)} mapped")

    return [translated[i] for i in range(len(items))], len(todo)


def group_by_source(
    items: list[ContentItem], localized: list[dict[str, str]]
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item, loc in zip(items, localized):
        label = sub_source_label(item)
        sources = item.metadata.get("merged_sources") or []
        groups[label].append({
            "title": loc["title"],
            "summary": loc["summary"],
            "url": str(item.url),
            "source": label,
            "merged_sources": sources,
            "published_at": item.published_at.astimezone(CN_TZ).strftime("%m-%d %H:%M"),
            "source_type": item.source_type.value,
        })
    for entries in groups.values():
        entries.sort(key=lambda e: e["published_at"], reverse=True)
    return dict(sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])))


def render_markdown(
    date: str, total_fetched: int, after_url: int, after_topic: int,
    translated_count: int, groups: dict[str, list[dict[str, Any]]],
) -> str:
    total = sum(len(v) for v in groups.values())
    lines = [
        "---",
        "layout: default",
        f'title: "Horizon Lite Digest: {date} (ZH)"',
        f"date: {date}",
        "lang: zh",
        "---",
        "",
        "{% raw %}",
        f"> 采集 {total_fetched} 条 → 链接去重 {after_url} 条 → 话题去重 {after_topic} 条；"
        f"共 {total} 条，来自 {len(groups)} 个来源，其中 {translated_count} 条外文已翻译。",
        "",
        "---",
        "",
    ]
    for source, entries in groups.items():
        lines.append(f"**{source}** ({len(entries)})")
        for idx, entry in enumerate(entries, 1):
            extra = f" · 同源：{'、'.join(s for s in entry['merged_sources'] if s != source)}" if len(entry["merged_sources"]) > 1 else ""
            lines.append(f"{idx}. [{entry['title']}]({entry['url']}) · {entry['published_at']}{extra}")
            if entry["summary"]:
                lines.append(f"   {entry['summary'][:240]}")
        lines.append("")
    lines.append("{% endraw %}")
    return "\n".join(lines) + "\n"


def _text(value: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": value}


def _markdown(content: str) -> dict[str, str]:
    return {"tag": "markdown", "content": content}


def _panel(title: str, content: str) -> dict[str, Any]:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {"title": _text(title)},
        "border": {"color": "grey", "corner_radius": "5px"},
        "elements": [_markdown(content)],
    }


def build_feishu_card(
    date: str, total_fetched: int, after_topic: int,
    translated_count: int, groups: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    total = sum(len(v) for v in groups.values())
    overview = (
        f"# Horizon 科技速递 · {date}\n\n"
        f"> 采集 {total_fetched} 条 → 话题去重后 {after_topic} 条 → 展示 {total} 条，"
        f"来自 {len(groups)} 个来源，{translated_count} 条外文已翻译。\n\n"
        "按来源展开查看，完整清单见日报站点。"
    )
    elements: list[dict[str, Any]] = [_markdown(overview)]

    MAX_PANELS = 20
    MAX_PER_PANEL = 12
    MAX_PANEL_CHARS = 2400
    items = list(groups.items())
    shown = items[:MAX_PANELS]
    rest = items[MAX_PANELS:]

    for source, entries in shown:
        body = []
        for idx, entry in enumerate(entries[:MAX_PER_PANEL], 1):
            line = f"{idx}. [{entry['title']}]({entry['url']}) · {entry['published_at']}"
            if entry["summary"]:
                line += f"\n   {entry['summary'][:100]}"
            body.append(line)
        content = "\n".join(body)[:MAX_PANEL_CHARS]
        if len(entries) > MAX_PER_PANEL:
            content += f"\n\n（本来源另有 {len(entries) - MAX_PER_PANEL} 条，见站点）"
        elements.append(_panel(f"{source} ({len(entries)})", content))

    if rest:
        rest_entries = [e for _, entries in rest for e in entries]
        body = [
            f"{i}. [{e['title']}]({e['url']}) · {e['source']}"
            for i, e in enumerate(rest_entries[:MAX_PER_PANEL], 1)
        ]
        content = "\n".join(body)[:MAX_PANEL_CHARS]
        if len(rest_entries) > MAX_PER_PANEL:
            content += f"\n\n（另有 {len(rest_entries) - MAX_PER_PANEL} 条，见站点）"
        elements.append(_panel(f"其他来源 ({len(rest)} 个 / {len(rest_entries)} 条)", content))

    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {"wide_screen_mode": True},
            "header": {"title": _text(f"Horizon 科技速递 · {date}"), "template": "blue"},
            "body": {"elements": elements},
        },
    }


async def send_feishu(url: str, card: dict[str, Any], console: Console) -> bool:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(url, json=card)
        detail = resp.text[:200]
        ok = resp.status_code == 200
        try:
            ok = ok and resp.json().get("code") == 0
        except ValueError:
            pass
        console_log(console, f"Webhook sent successfully (status={resp.status_code}) {detail}" if ok
                    else f"Webhook failed (status={resp.status_code}) {detail}",
                    "" if ok else "red")
        return ok
    except Exception as exc:
        console_log(console, f"Webhook error: {type(exc).__name__}: {exc}", "red")
        return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Lightweight Horizon digest")
    parser.add_argument("--hours", type=int, help="Collection window in hours")
    parser.add_argument("--no-ai", action="store_true", help="Skip topic dedup and translation")
    parser.add_argument("--no-webhook", action="store_true", help="Do not send Feishu notification")
    parser.add_argument("--dry-run", action="store_true", help="Do not write files or send webhook")
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    load_dotenv()
    console = Console(stderr=True)
    icons = get_icons()

    storage = StorageManager(data_dir="data")
    config = storage.load_config()
    hours = args.hours or config.collection.time_window_hours
    now_utc = datetime.now(timezone.utc)
    since = now_utc - timedelta(hours=hours)
    date = now_utc.astimezone(CN_TZ).strftime("%Y-%m-%d")

    console_log(console, f"📥 Collecting last {hours}h from configured sources (since {since.isoformat()})")
    report = await SourceCollector(config, console, icons).fetch(since)
    console_log(console, f"📥 Fetched {report.total_fetched} items from all sources")
    if report.sources_with_errors:
        console_log(console, f"Collection errors: {', '.join(report.sources_with_errors)}", "yellow")

    url_deduped = deduplication.merge_cross_source_duplicates(report.items)
    console_log(console, f"🔗 URL dedup: {report.total_fetched} → {len(url_deduped)}")
    after_url = len(url_deduped)

    abstracts = {i: raw_abstract(item) for i, item in enumerate(url_deduped)}
    items = url_deduped
    removed_topic = 0
    translated_count = 0

    if not args.no_ai:
        client = create_ai_client(config.ai)
        items, abstracts, removed_topic = await ai_topic_dedup(items, abstracts, client, console)
        console_log(console, f"🧹 Removed {removed_topic} topic duplicates → {len(items)} unique items")
        localized, translated_count = await translate_foreign(items, abstracts, client, console)
    else:
        localized = [{"title": item.title, "summary": abstracts[i]} for i, item in enumerate(items)]

    groups = group_by_source(items, localized)
    total = sum(len(v) for v in groups.values())
    console_log(console, f"📊 {len(groups)} sources, {total} items, {translated_count} translated")

    usage = get_usage_snapshot()
    console_log(
        console,
        f"Tokens       {usage.total_tokens} (in: {usage.total_input_tokens}, out: {usage.total_output_tokens})",
    )

    if not args.dry_run:
        target = Path("docs/_posts") / f"{date}-summary-zh.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        content = render_markdown(
            date, report.total_fetched, after_url, len(items), translated_count, groups
        )
        target.write_text(content, encoding="utf-8")
        console_log(console, f"💾 Saved {target} ({len(content.encode('utf-8'))} bytes)")

        if not args.no_webhook and config.webhook.enabled:
            raw_url = os.getenv(config.webhook.url_env, "").strip()
            if raw_url:
                card = build_feishu_card(
                    date, report.total_fetched, len(items), translated_count, groups
                )
                await send_feishu(raw_url, card, console)
            else:
                console_log(console, f"Webhook env {config.webhook.url_env} is empty, skipping", "yellow")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
