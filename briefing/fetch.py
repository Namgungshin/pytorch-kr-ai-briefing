"""① 수집: discuss.pytorch.kr 에서 지난 N시간 동안 새로 작성된 글을 가져온다."""

from __future__ import annotations

import html
import json
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
USER_AGENT = "pytorch-kr-ai-briefing/2.0 (+https://github.com/Namgungshin/pytorch-kr-ai-briefing)"


@dataclass
class Post:
    id: int
    title: str
    category: str
    url: str
    created_at_kst: str
    body: str
    body_error: str = ""


@dataclass
class FetchStats:
    scanned: int = 0
    skipped_old: int = 0
    skipped_pinned: int = 0
    skipped_category: int = 0
    body_errors: int = 0
    selected: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


def http_get_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def strip_html(raw: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fetch_recent_posts(cfg: dict, now_utc: datetime, lookback_hours: int, get_json=http_get_json) -> tuple[list[Post], FetchStats]:
    """latest.json 은 '마지막 댓글 시각' 순이라, 글 작성 시각(created_at)으로 다시 거른다."""
    base = cfg["forum_base_url"].rstrip("/")
    excluded = set(cfg.get("exclude_categories", []))
    max_posts = int(cfg.get("max_posts", 10))
    body_max = int(cfg.get("body_max_chars", 1500))

    categories = {
        c["id"]: c["name"]
        for c in get_json(f"{base}/categories.json").get("category_list", {}).get("categories", [])
    }
    topics = get_json(f"{base}/latest.json").get("topic_list", {}).get("topics", [])
    cutoff = now_utc - timedelta(hours=lookback_hours)

    stats = FetchStats(scanned=len(topics))
    posts: list[Post] = []
    for t in topics:
        if cfg.get("exclude_pinned", True) and t.get("pinned"):
            stats.skipped_pinned += 1
            continue
        created = parse_utc(t["created_at"])
        if created < cutoff:
            stats.skipped_old += 1
            continue
        category = categories.get(t.get("category_id"), "기타")
        if category in excluded:
            stats.skipped_category += 1
            continue

        body, body_error = "", ""
        try:
            detail = get_json(f"{base}/t/{t['id']}.json")
            first = detail.get("post_stream", {}).get("posts", [{}])[0]
            body = strip_html(first.get("cooked", ""))[:body_max]
        except Exception as exc:  # 본문 하나 실패해도 나머지는 계속 수집한다
            stats.body_errors += 1
            body_error = f"본문 수집 실패: {type(exc).__name__}"

        posts.append(Post(
            id=t["id"],
            title=t["title"],
            category=category,
            url=f"{base}/t/{t.get('slug', 'topic')}/{t['id']}",
            created_at_kst=created.astimezone(KST).strftime("%Y-%m-%d %H:%M"),
            body=body,
            body_error=body_error,
        ))
        if len(posts) >= max_posts:
            break

    stats.selected = len(posts)
    return posts, stats
