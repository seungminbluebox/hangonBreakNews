"""Production GNews collector and safe one-shot preview.

The production worker preserves the existing public ``breaking_news``
contract while storing the provider body in a private column. Provider
metadata is not mixed into the user-facing title. No body summary is generated.
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import partial
import json
import os
import time

from gnews_adapter import (
    GNewsClient,
    ScheduledHeadlineCollector,
    collect_default_headlines,
)
from news_selector import select_and_summarize
from news_pipeline import (
    SELECTION_RESPONSE_FORMAT,
    HEADLINE_RESPONSE_FORMAT,
    run_two_stage_pipeline,
    evidence_id,
    urgent_article,
)
from openrouter_budget import OpenRouterBudgetError, is_free_model
from cycle_logging import cycle_scope, current_context, log_event
from breaking_news_storage import (
    CONTENT_COLUMN_MODE_ENV,
    get_content_column_mode,
    prepare_breaking_news_row,
    private_source,
    recent_duplicate_context,
)


select_headlines = partial(select_and_summarize, headline_only=True)


DEFAULT_GNEWS_AI_MODEL = "openrouter/free"
DEFAULT_GNEWS_AI_BACKUP_MODEL = "openrouter/free"
# Google AI Studio free tier: each model has its own daily quota (500 requests as of 2026-11).
DEFAULT_GNEWS_GEMINI_MODELS = "gemini-3.1-flash-lite,gemini-3.5-flash-lite"
DEFAULT_CYCLE_SECONDS = 300
DEFAULT_DAILY_REQUEST_LIMIT = 950
DEFAULT_GNEWS_MAX_TOKENS = 8192
DEFAULT_AI_BATCH_SIZE = 10
RECENT_DUPLICATE_WINDOW_HOURS = 24
RECENT_DUPLICATE_LIMIT = 300
MAX_QUALITY_RETRIES = 3
MAX_CARRIED_QUALITY_RETRIES_PER_CYCLE = 10
PENDING_EXPIRY = timedelta(hours=3)


@dataclass
class TrackerState:
    """Process-local work queue.

    Failed AI or database work stays in ``pending`` for the next cycle.
    Successfully rejected or stored URLs stay in the bounded evaluated cache,
    while the database remains the durable duplicate source across restarts.
    """

    pending: dict[str, dict] = field(default_factory=dict)
    evaluated_urls: dict[str, None] = field(default_factory=dict)
    quality_retry_counts: dict[str, int] = field(default_factory=dict)
    evaluated_limit: int = 5000
    rejected: dict[str, tuple[str, datetime]] = field(default_factory=dict)
    first_seen: dict[str, datetime] = field(default_factory=dict)
    save_retry: dict[str, dict] = field(default_factory=dict)
    pending_selections: dict[str, tuple[str, dict]] = field(default_factory=dict)

    def enqueue(self, articles, now):
        for url, (_, expiry) in list(self.rejected.items()):
            if expiry <= now:
                self.rejected.pop(url)
        for article in articles:
            url = article.get("original_url")
            if not url or url in self.evaluated_urls:
                continue
            fingerprint = evidence_id(article)
            previous = self.rejected.get(url)
            if previous and previous[0] == fingerprint:
                continue
            changed = previous or (url in self.pending and evidence_id(self.pending[url]) != fingerprint)
            self.rejected.pop(url, None)
            if changed:
                self.save_retry.pop(url, None)
                self.pending_selections.pop(url, None)
                self.first_seen[url] = now - timedelta(minutes=10)
            self.pending[url] = article
            self.first_seen.setdefault(url, now)
        ready, waiting = {}, {}
        for url, article in list(self.pending.items()):
            age = _pending_age(article, now)
            if age is not None and age > PENDING_EXPIRY:
                self.complete(url)
            elif urgent_article(article) or url in self.save_retry or url in self.pending_selections:
                ready[url] = article
            else:
                waiting[url] = article
        # Flush the entire ordinary queue together, including newer candidates
        # from intervening ticks. Otherwise every cycle would just move by 10 min.
        if any(now - self.first_seen[url] >= timedelta(minutes=10) for url in waiting):
            ready.update(waiting)
        return ready

    def complete(self, url):
        self.first_seen.pop(url, None)
        self.pending.pop(url, None)
        self.pending_selections.pop(url, None)
        self.save_retry.pop(url, None)

    def reject(self, url, now):
        if url in self.pending:
            self.rejected[url] = (evidence_id(self.pending[url]), now + timedelta(hours=24))
        self.complete(url)

    def remember_evaluated(self, url: str) -> None:
        self.quality_retry_counts.pop(url, None)
        self.evaluated_urls.pop(url, None)
        self.evaluated_urls[url] = None
        while len(self.evaluated_urls) > self.evaluated_limit:
            oldest_url = next(iter(self.evaluated_urls))
            self.evaluated_urls.pop(oldest_url, None)


class DailyRequestBudget:
    """Count every attempted GNews HTTP request and stop before hard quota."""

    def __init__(self, limit=DEFAULT_DAILY_REQUEST_LIMIT, clock=None):
        self.limit = int(limit)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.day = None
        self.used = 0

    def consume(self) -> None:
        current_day = self.clock().astimezone(timezone.utc).date()
        if current_day != self.day:
            self.day = current_day
            self.used = 0
        if self.used >= self.limit:
            raise RuntimeError(
                f"GNews daily safety limit reached ({self.limit} requests)."
            )
        self.used += 1


def normalize_importance(value) -> int:
    """Round half-up and guarantee the integer range accepted by storage."""
    if isinstance(value, bool):
        raise ValueError("importance_score must be numeric")
    try:
        rounded = int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError("importance_score must be numeric") from error
    return min(10, max(7, rounded))


def to_breaking_news_row(news_item: dict, *, content_column_mode=None) -> dict:
    """Map selected facts using the explicitly configured schema contract."""
    return prepare_breaking_news_row({
        "title": news_item["normalized_title"],
        "importance_score": normalize_importance(news_item["importance_score"]),
        "category": news_item["category"],
        "original_url": news_item["original_url"],
        "source_content": private_source(news_item.get("raw_content")),
    }, mode=content_column_mode)


class SupabaseBreakingNewsRepository:
    """Exact-URL idempotency and writes for the existing breaking_news table."""

    def __init__(self, client, *, query_chunk_size=100, content_column_mode=None):
        self.content_column_mode = (
            get_content_column_mode() if content_column_mode is None
            else get_content_column_mode({CONTENT_COLUMN_MODE_ENV: content_column_mode})
        )
        self.client = client
        self.query_chunk_size = query_chunk_size

    def existing_urls(self, urls) -> set[str]:
        unique_urls = list(dict.fromkeys(url for url in urls if url))
        existing = set()
        for start in range(0, len(unique_urls), self.query_chunk_size):
            chunk = unique_urls[start : start + self.query_chunk_size]
            if not chunk:
                continue
            response = (
                self.client.table("breaking_news")
                .select("original_url")
                .in_("original_url", chunk)
                .execute()
            )
            existing.update(
                row["original_url"]
                for row in (response.data or [])
                if row.get("original_url")
            )
        return existing

    def recent_news(self, since: datetime, limit=RECENT_DUPLICATE_LIMIT) -> list[dict]:
        response = (
            self.client.table("breaking_news")
            .select("title,source_content,created_at")
            .gte("created_at", since.isoformat())
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return [
            recent_duplicate_context(row)
            for row in (response.data or [])
            if row.get("title") or private_source(row.get("source_content"))
        ]

    def save(self, news_item: dict) -> bool:
        url = news_item["original_url"]
        if self.existing_urls([url]):
            return False
        self.client.table("breaking_news").insert(
            to_breaking_news_row(news_item, content_column_mode=self.content_column_mode)
        ).execute()
        return True


def publish_breaking_news(news_item: dict, *, revalidate, push) -> None:
    """Preserve the existing page refresh and notification contract."""
    score = normalize_importance(news_item["importance_score"])
    # Headline-only contract: the body names the outlet, never source text.
    source = str(news_item.get("source_name") or "").strip()
    outlet = f"{source} 보도예요." if source else "실시간 속보에서 이어서 볼 수 있어요."
    if score >= 9:
        title, body = f"📌 {news_item['normalized_title']}", f"핵심 소식이에요. {outlet}"
        target_categories = ("breaking_news", "important_breaking_news")
    else:
        title, body = f"🌐 {news_item['normalized_title']}", outlet
        target_categories = ("breaking_news",)

    revalidate("/live")
    revalidate("/")
    push(
        title=title,
        body=body,
        url="/live",
        categories=target_categories,
    )


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _pending_age(item: dict, now: datetime) -> timedelta | None:
    """Return age, treating missing or malformed provider dates as expired."""
    value = item.get("published_at")
    if not isinstance(value, str) or not value.strip():
        return PENDING_EXPIRY + timedelta(seconds=1)
    try:
        created_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return PENDING_EXPIRY + timedelta(seconds=1)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc) - created_at.astimezone(timezone.utc)


def _filter_pipeline_candidates(items, *, state=None):
    """Apply the deterministic source filters shared by production and preview."""
    from news_selector import (
        EXCLUDED_FEED_SOURCE_IDS,
        _is_low_value_item,
        _is_minor_card_product_change,
        _is_obvious_analysis_title,
        _is_repackaged_old_event,
    )

    filtered = []
    excluded_urls = set()
    for item in items:
        url = item.get("original_url")
        if (
            item.get("source_id") in EXCLUDED_FEED_SOURCE_IDS
            or _is_obvious_analysis_title(item.get("raw_title") or "")
            or _is_minor_card_product_change(item)
            or _is_repackaged_old_event(item)
            or _is_low_value_item(item)
        ):
            if url:
                excluded_urls.add(url)
                if state is not None:
                    state.remember_evaluated(url)
        else:
            filtered.append(item)
    return filtered, excluded_urls


def run_cycle(
    client,
    generator,
    repository,
    publisher,
    state: TrackerState,
    *,
    collector=collect_default_headlines,
    selector=select_headlines,
    clock=lambda: datetime.now(timezone.utc),
    sleeper=time.sleep,
    output=print,
    batch_size=DEFAULT_AI_BATCH_SIZE,
):
    """Run one non-overlapping fetch, AI selection, save, and push cycle."""
    stats = {
        "fetched": 0,
        "fetch_failures": 0,
        "selected": 0,
        "saved": 0,
        "duplicates": 0,
        "rejected": 0,
        "quality_retries": 0,
        "quality_retry_exhausted": 0,
        "ai_failures": 0,
        "db_failures": 0,
        "ai_blocked": 0,
        "expired": 0,
    }

    fetched_at = clock()
    try:
        fetched_articles = collector(
            client,
            fetched_at=fetched_at,
            sleeper=sleeper,
        )
    except Exception as error:
        fetched_articles = []
        stats["fetch_failures"] += 1
        output(f"GNews fetch failed; existing pending work will continue: {error}")
    stats["fetched"] = len(fetched_articles)

    for item in fetched_articles:
        url = item.get("original_url")
        if not url or url in state.evaluated_urls:
            continue
        state.pending.setdefault(url, item)

    for url, item in list(state.pending.items()):
        age = _pending_age(item, fetched_at)
        if age is not None and age > PENDING_EXPIRY:
            state.pending.pop(url, None)
            state.quality_retry_counts.pop(url, None)
            state.remember_evaluated(url)
            stats["expired"] += 1

    try:
        duplicate_urls = repository.existing_urls(state.pending.keys())
    except Exception as error:
        output(f"DB duplicate check failed; pending work retained: {error}")
        stats["db_failures"] += 1
        stats["pending"] = len(state.pending)
        return stats

    for url in duplicate_urls:
        state.pending.pop(url, None)
        state.remember_evaluated(url)
    stats["duplicates"] = len(duplicate_urls)

    try:
        recent_news = repository.recent_news(
            fetched_at - timedelta(hours=RECENT_DUPLICATE_WINDOW_HOURS),
            limit=RECENT_DUPLICATE_LIMIT,
        )
    except Exception as error:
        recent_news = []
        stats["db_failures"] += 1
        output(f"Recent-news duplicate context unavailable; continuing: {error}")

    fresh_articles = [
        item
        for url, item in state.pending.items()
        if url not in state.quality_retry_counts
    ]
    carried_retries = [
        item
        for url, item in state.pending.items()
        if url in state.quality_retry_counts
    ][:MAX_CARRIED_QUALITY_RETRIES_PER_CYCLE]
    processing_batches = [
        *_chunks(fresh_articles, batch_size),
        *_chunks(carried_retries, batch_size),
    ]

    def save_selected(selected_by_url):
        for url, selected_item in selected_by_url.items():
            try:
                selected_item = selected_item.copy()
                selected_item["importance_score"] = normalize_importance(
                    selected_item["importance_score"]
                )
                was_saved = repository.save(selected_item)
            except Exception as error:
                stats["db_failures"] += 1
                output(f"DB insert failed; article retained for retry: {error}")
                continue

            state.pending.pop(url, None)
            state.remember_evaluated(url)
            if not was_saved:
                stats["duplicates"] += 1
                continue

            stats["saved"] += 1
            recent_news.append(
                {
                    "title": selected_item["normalized_title"],
                    "content": private_source(selected_item.get("raw_content")) or "",
                }
            )
            try:
                publisher(selected_item)
            except Exception as error:
                output(f"News saved, but notification failed: {error}")

    for batch in processing_batches:
        try:
            selected_articles = selector(
                batch,
                generator,
                recent_news=recent_news,
            )
        except OpenRouterBudgetError as error:
            stats["ai_blocked"] += 1
            partial_by_url = {
                item["original_url"]: item
                for item in getattr(error, "partial_results", ())
                if item.get("original_url") in state.pending
            }
            stats["selected"] += len(partial_by_url)
            save_selected(partial_by_url)
            output(
                f"AI requests blocked ({type(error).__name__}); "
                f"{len(batch) - len(partial_by_url)} "
                "article(s) retained for a later cycle."
            )
            break
        except Exception as error:
            stats["ai_failures"] += 1
            output(f"AI selection failed; {len(batch)} article(s) retained: {error}")
            continue

        retryable_urls = {
            url
            for url in getattr(selected_articles, "retryable_urls", frozenset())
            if url in state.pending
        }
        selected_by_url = {
            item["original_url"]: item
            for item in selected_articles
            if item.get("original_url") in state.pending
        }
        stats["selected"] += len(selected_by_url)

        for source in batch:
            url = source["original_url"]
            if url in selected_by_url:
                continue
            if url in retryable_urls:
                retry_count = state.quality_retry_counts.get(url, 0) + 1
                stats["quality_retries"] += 1
                if retry_count >= MAX_QUALITY_RETRIES:
                    state.pending.pop(url, None)
                    state.remember_evaluated(url)
                    stats["quality_retry_exhausted"] += 1
                else:
                    state.quality_retry_counts[url] = retry_count
                continue
            state.pending.pop(url, None)
            state.remember_evaluated(url)
            stats["rejected"] += 1

        save_selected(selected_by_url)

    stats["pending"] = len(state.pending)
    output(
        "GNews cycle: "
        f"fetched={stats['fetched']} selected={stats['selected']} "
        f"saved={stats['saved']} rejected={stats['rejected']} "
        f"quality_retries={stats['quality_retries']} "
        f"quality_retry_exhausted={stats['quality_retry_exhausted']} "
        f"duplicates={stats['duplicates']} expired={stats['expired']} "
        f"ai_blocked={stats['ai_blocked']} pending={stats['pending']}"
    )
    return stats


def _run_simple_cycle(
    client,
    generator,
    repository,
    publisher,
    state: TrackerState,
    *,
    collector=collect_default_headlines,
    clock=lambda: datetime.now(timezone.utc),
    sleeper=time.sleep,
    output=print,
    _stats=None,
):
    """Process eligible articles with the provider-specific selection and headline stages."""
    defaults = {
        "fetched": 0,
        "candidates": 0,
        "selected": 0,
        "saved": 0,
        "duplicates": 0,
        "rejected": 0,
        "ai_failures": 0,
        "ai_blocked": 0,
        "db_failures": 0,
        "quality_failed": 0,
        "source_fallbacks": 0,
        "notify_failures": 0,
        "fetch_failures": 0,
        "cut": 0,
    }
    stats = _stats if _stats is not None else {}
    for key, value in defaults.items():
        stats.setdefault(key, value)
    direct = getattr(generator, "provider", None) == "gemini"
    if not direct:
        state.pending.clear()
    state.quality_retry_counts.clear()
    fetched_at = clock()
    try:
        fetched_articles = collector(client, fetched_at=fetched_at, sleeper=sleeper)
    except Exception as error:
        stats["fetch_failures"] += 1
        context = current_context()
        if context is not None:
            context.failure_stage = "fetch"
            context.failure_reason = type(error).__name__
        log_event("gnews_fetch_failed", level=40, stage="fetch", error=type(error).__name__)
        return stats
    stats["fetched"] = len(fetched_articles)
    articles_by_url = state.enqueue(fetched_articles, fetched_at) if direct else {
        item.get("original_url"): item
        for item in fetched_articles
        if item.get("original_url") and item.get("original_url") not in state.evaluated_urls
    }
    try:
        context = current_context()
        if context is not None:
            context.set_stage("context")
        duplicate_urls = repository.existing_urls(articles_by_url)
        recent_news = repository.recent_news(
            fetched_at - timedelta(hours=RECENT_DUPLICATE_WINDOW_HOURS),
            limit=RECENT_DUPLICATE_LIMIT,
        )
    except Exception as error:
        stats["db_failures"] += 1
        context = current_context()
        if context is not None:
            context.failure_stage = "context"
            context.failure_reason = type(error).__name__
        log_event("db_context_failed", level=40, stage="context", error=type(error).__name__)
        return stats
    for url in duplicate_urls:
        articles_by_url.pop(url, None)
        state.complete(url)
        state.remember_evaluated(url)
    stats["duplicates"] = len(duplicate_urls)
    ready_saves = [state.save_retry[url] for url in articles_by_url if url in state.save_retry]
    candidates = [item for url, item in articles_by_url.items() if url not in state.save_retry]
    filtered, excluded_urls = _filter_pipeline_candidates(candidates, state=None if direct else state)
    if direct:
        for url in excluded_urls:
            state.reject(url, fetched_at)
    stats["candidates"] = len(filtered)
    stats["rejected"] += len(excluded_urls)
    if not filtered and not ready_saves:
        return stats
    try:
        stage_options = {"pending_selections": state.pending_selections} if direct else {}
        result = run_two_stage_pipeline(filtered, generator, recent_news=recent_news, **stage_options)
    except OpenRouterBudgetError as error:
        if not stats.get("ai_blocked"):
            stats["ai_blocked"] += 1
        context = current_context()
        if context is not None:
            context.failure_stage = "ai"
            context.failure_reason = "budget_blocked"
        return stats
    except Exception as error:
        stats["ai_failures"] += 1
        context = current_context()
        if context is not None:
            context.failure_stage = "ai"
            context.failure_reason = type(error).__name__
        return stats
    for url in result.evaluated_urls:
        if direct:
            state.reject(url, fetched_at)
        else:
            state.remember_evaluated(url)
    if direct:
        result.selected[:0] = ready_saves
        unresolved = {item["original_url"] for item in filtered} - result.evaluated_urls - {
            item["original_url"] for item in result.selected}
        overdue = [url for url in unresolved if fetched_at - state.first_seen[url] >= timedelta(minutes=15)]
        if overdue:
            log_event("news_unprocessed", level=30, count=len(overdue))
            for url in overdue:
                state.complete(url)
    stats["cut"] = len(result.cut_urls)
    stats["selected"] = len(result.selected)
    stats["quality_failed"] = getattr(result, "quality_failed", 0)
    stats["source_fallbacks"] = getattr(result, "source_fallbacks", 0)
    stats["rejected"] += len(result.evaluated_urls)
    context = current_context()
    if context is not None and result.selected:
        context.set_stage("save")
    for item in result.selected:
        try:
            if direct:
                state.save_retry[item["original_url"]] = item
            normalized = item.copy()
            normalized["importance_score"] = normalize_importance(
                normalized["importance_score"]
            )
            saved = repository.save(normalized)
        except Exception as error:
            stats["db_failures"] += 1
            context = current_context()
            if context is not None:
                context.failure_stage = "save"
                context.failure_reason = type(error).__name__
            log_event("db_insert_failed", level=40, stage="save", error=type(error).__name__)
            continue
        state.complete(item["original_url"])
        state.remember_evaluated(item["original_url"])
        if not saved:
            stats["duplicates"] += 1
            continue
        stats["saved"] += 1
        try:
            context = current_context()
            if context is not None:
                context.set_stage("notify")
            publisher(normalized)
        except Exception as error:
            stats["notify_failures"] += 1
            context = current_context()
            if context is not None:
                context.failure_stage = "notify"
                context.failure_reason = type(error).__name__
            log_event("notification_failed", level=40, stage="notify", error=type(error).__name__)
    return stats


def run_simple_cycle(*args, **kwargs):
    """Run one current-fetch cycle and emit exactly one structured summary."""
    output_sink = kwargs.get("output")
    if output_sink is print:
        output_sink = None
    with cycle_scope(output=output_sink) as context:
        try:
            stats = _run_simple_cycle(*args, _stats=context.stats, **kwargs)
        except Exception as error:
            context.failure_stage = context.stage
            context.failure_reason = type(error).__name__
            log_event("cycle_failed", level=40, stage=context.stage, error=type(error).__name__)
            log_event(
                "cycle_trace",
                level=10,
                stage=context.stage,
                location="gnews_tracker.run_simple_cycle",
            )
            raise
        if context.stats.get("ai_blocked"):
            context.set_status("blocked")
        elif (
            context.stats.get("ai_failures")
            or context.stats.get("db_failures")
            or context.stats.get("notify_failures")
        ):
            context.set_status("failed")
        elif context.stats.get("fetch_failures"):
            context.set_status(
                "partial" if context.stats.get("fetched") else "fetch_failed"
            )
        elif context.stats.get("quality_failed") or context.stats.get("source_fallbacks"):
            context.set_status("partial")
        elif not context.stats.get("candidates"):
            context.set_status("empty")
        else:
            context.set_status("ok")
        return stats


def next_cycle_delay(started_at, finished_at, *, interval_seconds=DEFAULT_CYCLE_SECONDS):
    """Return only the unused part of a start-to-start interval."""
    return max(0, interval_seconds - (finished_at - started_at))


def run_forever(
    cycle,
    *,
    interval_seconds=DEFAULT_CYCLE_SECONDS,
    monotonic=time.monotonic,
    sleeper=time.sleep,
    output=print,
):
    """Run one cycle at a time; a slow cycle never overlaps the next one."""
    output(f"GNews production tracker started ({interval_seconds}s interval).")
    while True:
        started_at = monotonic()
        try:
            cycle()
        except KeyboardInterrupt:
            raise
        except Exception as error:
            log_event("cycle_failed", level=40, stage="cycle", error=type(error).__name__)
        finished_at = monotonic()
        delay = next_cycle_delay(
            started_at,
            finished_at,
            interval_seconds=interval_seconds,
        )
        if delay:
            sleeper(delay)


def run_dry_run(
    api_key,
    generator,
    *,
    client_factory=GNewsClient,
    collector=collect_default_headlines,
    selector=select_headlines,
    clock=lambda: datetime.now(timezone.utc),
    sleeper=time.sleep,
    output=print,
    batch_size=DEFAULT_AI_BATCH_SIZE,
):
    """Fetch once and print fields useful for reviewing source quality."""
    output(
        "GNews dry run: fetching Korea, US, and world business headlines "
        "plus world headlines..."
    )
    client = client_factory(api_key=api_key)
    collected_articles = collector(
        client,
        fetched_at=clock(),
        sleeper=sleeper,
    )
    if selector is select_headlines or selector is select_and_summarize:
        filtered, _ = _filter_pipeline_candidates(collected_articles)
        result = run_two_stage_pipeline(filtered, generator)
        articles = result.selected
        preview = [
            {
                "market_scope": item["market_scope"],
                "source_name": item["source_name"],
                "published_at": item["published_at"],
                "title": item["normalized_title"],
                "importance_score": item["importance_score"],
                "category": item["category"],
                "news_type": item["news_type"],
                "selection_reason": item["selection_reason"],
                "raw_title": item["raw_title"],
                "original_url": item["original_url"],
            }
            for item in articles
        ]
        output(json.dumps(preview, ensure_ascii=False, indent=2))
        return articles

    # Keep the injectable legacy selector contract for existing callers.
    batches = list(_chunks(collected_articles, batch_size))
    output(
        f"GNews dry run: fetched={len(collected_articles)} "
        f"ai_batches={len(batches)}"
    )
    articles = []
    failed_batches = 0
    for batch_number, batch in enumerate(batches, start=1):
        output(
            f"GNews dry run: processing AI batch "
            f"{batch_number}/{len(batches)} ({len(batch)} articles)..."
        )
        try:
            articles.extend(selector(batch, generator))
        except Exception as error:
            failed_batches += 1
            output(
                f"GNews dry run: AI batch {batch_number}/{len(batches)} "
                f"failed and was discarded: {error}"
            )
    if failed_batches:
        output(
            f"GNews dry run warning: {failed_batches}/{len(batches)} AI batch(es) "
            "failed. No failed batch result will be stored."
        )
    preview = [
        {
            "market_scope": item["market_scope"],
            "source_name": item["source_name"],
            "published_at": item["published_at"],
            "title": item["normalized_title"],
            "importance_score": item["importance_score"],
            "category": item["category"],
            "news_type": item["news_type"],
            "selection_reason": item["selection_reason"],
            "raw_title": item["raw_title"],
            "original_url": item["original_url"],
        }
        for item in articles
    ]
    output(json.dumps(preview, ensure_ascii=False, indent=2))
    return articles


def run_production(
    api_key,
    generator,
    *,
    environment=os.environ,
    interval_seconds=DEFAULT_CYCLE_SECONDS,
    output=print,
):
    """Build live dependencies lazily, then start the production loop."""
    content_column_mode = get_content_column_mode(environment)
    from supabase import create_client
    from push_notification import send_push_notification
    from revalidate import revalidate_path

    supabase = create_client(
        environment["SUPABASE_URL"],
        environment["SUPABASE_KEY"],
    )
    repository = SupabaseBreakingNewsRepository(supabase, content_column_mode=content_column_mode)
    publisher = partial(
        publish_breaking_news,
        revalidate=revalidate_path,
        push=send_push_notification,
    )
    state = TrackerState()
    request_budget = DailyRequestBudget(
        limit=int(environment.get("GNEWS_DAILY_SAFETY_LIMIT", DEFAULT_DAILY_REQUEST_LIMIT))
    )
    client = GNewsClient(
        api_key=api_key,
        before_request=request_budget.consume,
    )

    cycle = partial(
        run_simple_cycle,
        client,
        generator,
        repository,
        publisher,
        state,
        collector=ScheduledHeadlineCollector(),
        output=output,
    )
    return run_forever(
        cycle,
        interval_seconds=interval_seconds,
        output=output,
    )


class GNewsStageGenerator:
    supports_stage_options = True

    def __init__(
        self,
        *,
        model_name,
        backup_model_name,
        selection_max_tokens,
        summary_max_tokens,
        gemini_api_key=None,
        gemini_models=(),
        provider="auto",
        use_openrouter_fallback=True,
        environment=None,
    ):
        from llm_helper import (
            gemini_generate_content,
            resolve_llm_provider,
            safe_generate_content,
        )

        self.provider = resolve_llm_provider(provider=provider)
        self.environment = os.environ if environment is None else environment
        self._safe_generate_content = safe_generate_content
        self._gemini_generate_content = gemini_generate_content
        if self.provider == "openrouter":
            self.gemini_models = ()
            self._gemini_api_key = None
            self.use_openrouter_fallback = True
        elif self.provider == "gemini":
            normalized_key = gemini_api_key.strip() if isinstance(gemini_api_key, str) else ""
            normalized_models = tuple(
                name.strip() for name in gemini_models if isinstance(name, str) and name.strip()
            )
            if not normalized_key:
                raise ValueError(
                    "GEMINI_API_KEY (or GNEWS_GEMINI_API_KEY) must be configured when BREAKING_LLM_PROVIDER=gemini."
                )
            if not normalized_models:
                raise ValueError(
                    "At least one Gemini model must be configured when BREAKING_LLM_PROVIDER=gemini."
                )
            self.gemini_models = normalized_models
            self._gemini_api_key = normalized_key
            self.use_openrouter_fallback = False
        else:
            # Default/auto preserves 1b1f883: free Google AI Studio models go first; OpenRouter free router is last resort.
            self.gemini_models = tuple(gemini_models) if gemini_api_key else ()
            self._gemini_api_key = gemini_api_key
            self.use_openrouter_fallback = bool(use_openrouter_fallback)

        self.model_name = model_name
        self.backup_model_name = backup_model_name
        self.selection_max_tokens = selection_max_tokens
        self.summary_max_tokens = summary_max_tokens
        if self.provider == "gemini":
            self.func = gemini_generate_content
            self.keywords = {
                "model_name": self.gemini_models[0],
                "backup_model_name": self.gemini_models[-1],
                "response_format": SELECTION_RESPONSE_FORMAT,
                "request_timeout": 60,
            }
        else:
            self.func = safe_generate_content
            self.keywords = {
                "max_retries": 1,
                "model_name": model_name,
                "backup_model_name": backup_model_name,
                "response_format": SELECTION_RESPONSE_FORMAT,
                "provider_preferences": {
                    "require_parameters": True,
                    "allow_fallbacks": True,
                },
                "request_timeout": 60,
            }

    def __call__(self, prompt, *, stage="selection", **options):
        from llm_helper import AIRequestError, _safe_model_log_label

        response_format = (
            SELECTION_RESPONSE_FORMAT if stage == "selection" else HEADLINE_RESPONSE_FORMAT
        )
        max_tokens = (
            self.selection_max_tokens if stage == "selection" else self.summary_max_tokens
        )
        if self.provider == "gemini":
            from llm_helper import paid_gemini_request
            return paid_gemini_request(
                prompt, models=self.gemini_models, key=self._gemini_api_key, env=self.environment,
                stage="select" if stage == "selection" else "headline", max_tokens=max_tokens, **options,
            )
        last_gemini_error = None
        for gemini_model in self.gemini_models:
            try:
                return self._gemini_generate_content(
                    prompt,
                    model_name=gemini_model,
                    api_key=self._gemini_api_key,
                    response_format=response_format,
                    request_timeout=60,
                    max_tokens=max_tokens,
                )
            except AIRequestError as error:
                last_gemini_error = error
                log_event(
                    "ai_route_failed",
                    level=30,
                    stage=stage,
                    model=_safe_model_log_label(gemini_model),
                    reason=error.reason,
                    status_code=error.status_code,
                )
        if not self.use_openrouter_fallback:
            if last_gemini_error is not None:
                raise last_gemini_error
            raise AIRequestError("unexpected_error")
        return self._safe_generate_content(
            prompt,
            max_retries=1,
            model_name=self.model_name,
            backup_model_name=self.backup_model_name,
            response_format=response_format,
            provider_preferences={
                "require_parameters": True,
                "allow_fallbacks": True,
            },
            request_timeout=60,
            max_tokens=max_tokens,
            raise_on_failure=True,
            provider="openrouter",
        )


def _build_generator(environment):
    from llm_helper import _safe_model_log_label, resolve_llm_route

    route = resolve_llm_route(
        environment,
        default_auto_gemini_models=tuple(
            name.strip()
            for name in DEFAULT_GNEWS_GEMINI_MODELS.split(",")
            if name.strip()
        ),
    )

    def positive_int(name):
        value = int(environment.get(name, DEFAULT_GNEWS_MAX_TOKENS))
        if value <= 0:
            raise ValueError(f"{name} must be a positive integer")
        return value

    selection_max_tokens = positive_int("GNEWS_SELECTION_MAX_TOKENS")
    summary_max_tokens = positive_int("GNEWS_SUMMARY_MAX_TOKENS")

    if route.provider == "gemini":
        if not route.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY (or GNEWS_GEMINI_API_KEY) must be configured when BREAKING_LLM_PROVIDER=gemini."
            )
        log_event(
            "ai_route_config",
            level=20,
            provider="gemini",
            gemini="enabled",
            openrouter="disabled",
            primary_model=_safe_model_log_label(route.gemini_models[0]),
            backup_model=_safe_model_log_label(route.gemini_models[-1]),
        )
        return GNewsStageGenerator(
            model_name=route.gemini_models[0],
            backup_model_name=route.gemini_models[-1],
            selection_max_tokens=selection_max_tokens,
            summary_max_tokens=summary_max_tokens,
            gemini_api_key=route.gemini_api_key,
            gemini_models=route.gemini_models,
            provider="gemini",
            use_openrouter_fallback=False,
            environment=environment,
        )

    model_name = environment.get("GNEWS_AI_MODEL_NAME", DEFAULT_GNEWS_AI_MODEL)
    backup_model_name = environment.get(
        "GNEWS_AI_BACKUP_MODEL", DEFAULT_GNEWS_AI_BACKUP_MODEL
    )
    if not is_free_model(model_name) or not is_free_model(backup_model_name):
        raise ValueError("GNews AI models must be free OpenRouter models.")

    if route.provider == "openrouter":
        log_event(
            "ai_route_config",
            level=20,
            provider="openrouter",
            gemini="disabled",
            reason="provider_openrouter",
        )
    elif route.gemini_api_key is None:
        log_event("ai_route_config", level=30, gemini="disabled", reason="missing_key")
    return GNewsStageGenerator(
        model_name=model_name,
        backup_model_name=backup_model_name,
        selection_max_tokens=selection_max_tokens,
        summary_max_tokens=summary_max_tokens,
        gemini_api_key=route.gemini_api_key,
        gemini_models=route.gemini_models,
        provider=route.provider,
        use_openrouter_fallback=route.use_openrouter_fallback,
    )


def main(
    environment=os.environ,
    generator=None,
    runner=None,
    *,
    dry_run=False,
    dry_run_runner=run_dry_run,
    production_runner=run_production,
):
    """Validate configuration and run production by default."""
    from llm_helper import resolve_llm_route

    route = resolve_llm_route(environment)

    if not (environment.get("GNEWS_API_KEY") or "").strip():
        raise SystemExit("GNEWS_API_KEY is not configured.")
    if route.provider == "gemini":
        if not route.gemini_api_key:
            raise SystemExit("GEMINI_API_KEY is not configured.")
    else:
        if not (environment.get("OPENROUTER_API_KEY") or "").strip():
            raise SystemExit("OPENROUTER_API_KEY is not configured.")

    # ``runner`` is retained for callers of the earlier one-shot interface.
    if not dry_run and runner is None:
        for key_name in ("SUPABASE_URL", "SUPABASE_KEY"):
            if not environment.get(key_name):
                raise SystemExit(f"{key_name} is not configured.")

    if generator is None:
        generator = _build_generator(environment)

    api_key = environment["GNEWS_API_KEY"]
    if runner is not None:
        return runner(api_key, generator)
    if dry_run:
        return dry_run_runner(api_key, generator)
    return production_runner(api_key, generator, environment=environment)


def cli(argv=None):
    parser = argparse.ArgumentParser(description="GNews breaking-news tracker")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and print one preview without database or push side effects",
    )
    args = parser.parse_args(argv)
    return main(dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ModuleNotFoundError:
        pass

    cli()
