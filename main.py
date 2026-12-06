#!/usr/bin/env python3
"""
PyTorch Korea Daily AI Briefing Pipeline

Discourse 공개 JSON API에서 신규 글을 수집하고,
설정(config.json)에 따라 필터링 -> AI 요약 -> 품질 검수 -> 마크다운 발행 및 운영 로그 기록을 수행합니다.
외부 패키지 설치 없이 Python 표준 라이브러리만으로 동작합니다.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
USER_AGENT = "PyTorchKR-AI-Briefing-Bot/1.0"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def http_get_json(url: str, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def strip_html(raw_html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_iso_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fetch_recent_posts(
    config: dict[str, Any],
    now_utc: datetime,
    lookback_hours: int,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """
    latest.json은 '최근 댓글 순(last_posted_at)'으로 정렬되므로,
    반드시 '최초 작성 시각(created_at)' 기준으로 신규 글만 필터링합니다.
    """
    base_url = config["forum_base_url"].rstrip("/")
    exclude_categories = set(config.get("exclude_categories", []))
    exclude_pinned = bool(config.get("exclude_pinned", True))
    max_posts = int(config.get("max_posts", 10))
    body_max_chars = int(config.get("body_max_chars", 2500))

    cats_data = http_get_json(f"{base_url}/categories.json")
    categories = {
        c["id"]: c["name"]
        for c in cats_data.get("category_list", {}).get("categories", [])
    }

    latest_data = http_get_json(f"{base_url}/latest.json")
    topics = latest_data.get("topic_list", {}).get("topics", [])

    cutoff = now_utc - timedelta(hours=lookback_hours)
    stats = {
        "scanned": len(topics),
        "skipped_old": 0,
        "skipped_pinned": 0,
        "skipped_category": 0,
        "selected": 0,
        "body_fetch_errors": 0,
    }

    selected: list[dict[str, Any]] = []
    for topic in topics:
        if exclude_pinned and topic.get("pinned"):
            stats["skipped_pinned"] += 1
            continue

        created_at = parse_iso_utc(topic["created_at"])
        if created_at < cutoff:
            stats["skipped_old"] += 1
            continue

        category_name = categories.get(topic.get("category_id"), "기타")
        if category_name in exclude_categories:
            stats["skipped_category"] += 1
            continue

        tid = topic["id"]
        slug = topic.get("slug", "topic")
        url = f"{base_url}/t/{slug}/{tid}"

        body_text = ""
        try:
            detail = http_get_json(f"{base_url}/t/{tid}.json")
            first_post = detail.get("post_stream", {}).get("posts", [{}])[0]
            body_text = strip_html(first_post.get("cooked", ""))[:body_max_chars]
        except Exception as exc:
            stats["body_fetch_errors"] += 1
            body_text = f"(본문 수집 실패: {exc})"

        selected.append(
            {
                "id": tid,
                "title": topic["title"],
                "category": category_name,
                "created_at_kst": created_at.astimezone(KST).strftime("%Y-%m-%d %H:%M"),
                "views": topic.get("views", 0),
                "like_count": topic.get("like_count", 0),
                "posts_count": topic.get("posts_count", 1),
                "url": url,
                "body": body_text,
            }
        )
        if len(selected) >= max_posts:
            break

    stats["selected"] = len(selected)
    return selected, stats


def build_summary_prompt(post: dict[str, Any]) -> str:
    return (
        "당신은 AI/ML 엔지니어를 위한 기술 브리핑 에디터입니다.\n"
        "아래 파이토치 한국 사용자 모임 게시글을 읽고 한국어로 핵심만 간결하게 요약하세요.\n\n"
        "출력 규칙:\n"
        "- 반드시 '- '로 시작하는 불릿 포인트 3개로 작성하세요.\n"
        "- 1번 불릿: 무엇에 관한 글/도구/논문인지 한 줄 핵심\n"
        "- 2번 불릿: 주요 특징, 수치, 또는 기술적 포인트\n"
        "- 3번 불릿: 실무자 관점에서 참고할 점이나 한계/주의사항\n"
        "- 전체 길이는 100~450자 이내로 유지하고, 불필요한 인사말이나 제목 반복은 쓰지 마세요.\n\n"
        f"[카테고리] {post['category']}\n"
        f"[제목] {post['title']}\n"
        f"[본문]\n{post['body']}\n"
    )


def call_gemini_api(prompt: str, llm_cfg: dict[str, Any], api_key: str) -> str:
    model = llm_cfg.get("model", "gemini-2.5-flash")
    temperature = float(llm_cfg.get("temperature", 0.2))
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature},
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    candidates = result.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini API returned no candidates")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "\n".join(p.get("text", "") for p in parts).strip()


def call_openai_compatible_api(prompt: str, llm_cfg: dict[str, Any], api_key: str) -> str:
    base_url = llm_cfg.get("base_url", "https://api.exaone.ai/v1").rstrip("/")
    model = llm_cfg.get("model", "k-exaone_v2.5")
    temperature = float(llm_cfg.get("temperature", 0.2))
    url = f"{base_url}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }
    if llm_cfg.get("reasoning_effort"):
        payload["reasoning_effort"] = llm_cfg["reasoning_effort"]
    if llm_cfg.get("max_tokens"):
        payload["max_tokens"] = int(llm_cfg["max_tokens"])
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("LLM API returned no choices")
    content = choices[0].get("message", {}).get("content", "") or ""
    # 추론 모델이 <thought> 또는 <think> 태그를 포함하는 경우 최종 요약만 추출
    content = re.sub(r"<(thought|think)>.*?</\1>", "", content, flags=re.S | re.I)
    return content.strip()


def call_llm_api(prompt: str, llm_cfg: dict[str, Any], api_key: str) -> str:
    provider = llm_cfg.get("provider", "gemini")
    if provider == "gemini":
        return call_gemini_api(prompt, llm_cfg, api_key)
    if provider == "openai_compatible":
        return call_openai_compatible_api(prompt, llm_cfg, api_key)
    raise ValueError(f"Unsupported LLM provider: {provider}")


def extractive_fallback_summary(post: dict[str, Any]) -> str:
    """API 키가 없거나, --dry-run이거나, LLM 호출이 모두 실패했을 때 쓰는 규칙 기반 대체 요약.
    AI 요약이 아니므로 결과에는 항상 FALLBACK으로 표시하고 검수 통과 건수에서 뺀다."""
    body = post["body"]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?다])\s+", body) if len(s.strip()) > 15]
    picks = sentences[:3] if sentences else [body[:200] or post["title"]]
    return "\n".join(f"- {p[:140]}" for p in picks)


def validate_summary(summary: str, qc_cfg: dict[str, Any]) -> tuple[bool, list[str]]:
    """AX Operator 관점의 자동 품질 검수(QC) 체크"""
    issues: list[str] = []
    min_len = int(qc_cfg.get("min_summary_length", 40))
    max_len = int(qc_cfg.get("max_summary_length", 700))

    if len(summary) < min_len:
        issues.append(f"요약 길이 부족 ({len(summary)} < {min_len})")
    if len(summary) > max_len:
        issues.append(f"요약 길이 초과 ({len(summary)} > {max_len})")

    if qc_cfg.get("require_bullet_points", True):
        bullets = [line for line in summary.splitlines() if line.strip().startswith(("- ", "* "))]
        min_bullets = int(qc_cfg.get("min_bullet_count", 2))
        if len(bullets) < min_bullets:
            issues.append(f"불릿 개수 부족 ({len(bullets)} < {min_bullets})")

    for phrase in qc_cfg.get("forbidden_phrases", []):
        if phrase in summary:
            issues.append(f"금지 문구 포함: '{phrase}'")

    return (len(issues) == 0), issues


NUMBER_PATTERN = re.compile(r"\d+(?:[.,]\d+)*")


def normalize_number(token: str) -> str:
    """'1,500' -> '1500'. 소수점은 그대로 둔다."""
    return re.sub(r",(?=\d{3}\b)", "", token)


def check_numbers_in_source(summary: str, source: str) -> list[str]:
    """내용 검수: 요약에 나온 숫자가 원문 본문(+제목)에도 있는지 대조한다.
    원문에 없는 숫자는 AI가 지어냈거나 단위를 바꿨을 수 있으므로 사람이 확인하도록 돌린다.
    숫자가 맞는지까지는 판단하지 않는다(사실 검증은 사람 몫)."""
    source_numbers = {normalize_number(n) for n in NUMBER_PATTERN.findall(source)}
    missing: list[str] = []
    for token in NUMBER_PATTERN.findall(summary):
        num = normalize_number(token)
        if num not in source_numbers and num not in missing:
            missing.append(num)
    return missing


def summarize_with_qc(
    post: dict[str, Any],
    config: dict[str, Any],
    api_key: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    """결과 status는 셋 중 하나:
    - PASS: AI 요약이 형식 검수와 숫자 대조를 모두 통과
    - CHECK NEEDED: AI 요약이지만 검수에 걸림 → 사람이 확인
    - FALLBACK: AI 요약이 아님(규칙 기반 대체 요약). 형식이 맞아도 PASS로 세지 않는다
    """
    llm_cfg = config.get("llm", {})
    qc_cfg = config.get("quality_checks", {})
    max_retries = int(llm_cfg.get("max_retries", 1))

    def _fallback(reason_mode: str, reason_issues: list[str], retries: int) -> dict[str, Any]:
        summary = extractive_fallback_summary(post)
        return {
            "summary": summary,
            "mode": reason_mode,
            "status": "FALLBACK",
            "qc_passed": False,
            "qc_issues": ["AI 요약 아님(규칙 기반 대체 요약)"] + reason_issues,
            "retries": retries,
        }

    if dry_run:
        return _fallback("fallback-dry-run", [], 0)
    if not api_key:
        return _fallback("fallback-no-api-key", ["API 키 없음"], 0)

    prompt = build_summary_prompt(post)
    last_summary = ""
    last_issues: list[str] = []

    provider = llm_cfg.get("provider", "gemini")
    model_label = f"{provider}:{llm_cfg.get('model')}"

    for attempt in range(max_retries + 1):
        try:
            summary = call_llm_api(prompt, llm_cfg, api_key)
            passed, issues = validate_summary(summary, qc_cfg)
            if passed:
                # 형식 검수 통과 후 내용 검수(숫자 대조). 재시도하지 않고 사람에게 넘긴다.
                if qc_cfg.get("check_numbers_in_source", True):
                    missing = check_numbers_in_source(summary, f"{post['title']} {post['body']}")
                    if missing:
                        return {
                            "summary": summary,
                            "mode": model_label,
                            "status": "CHECK NEEDED",
                            "qc_passed": False,
                            "qc_issues": [f"원문에 없는 숫자: {', '.join(missing)}"],
                            "retries": attempt,
                        }
                return {
                    "summary": summary,
                    "mode": model_label,
                    "status": "PASS",
                    "qc_passed": True,
                    "qc_issues": [],
                    "retries": attempt,
                }
            last_summary = summary
            last_issues = issues
        except Exception as exc:
            last_issues = [f"LLM 호출 오류: {exc}"]

    if not last_summary:
        # LLM이 한 번도 결과를 주지 못함 → 대체 요약으로 채우되 FALLBACK으로 표시
        return _fallback("fallback-after-llm-error", last_issues, max_retries)

    return {
        "summary": last_summary,
        "mode": model_label,
        "status": "CHECK NEEDED",
        "qc_passed": False,
        "qc_issues": last_issues,
        "retries": max_retries,
    }


def count_statuses(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"PASS": 0, "CHECK NEEDED": 0, "FALLBACK": 0}
    for item in items:
        counts[item["status"]] += 1
    return counts


def render_markdown(
    date_str: str,
    lookback_hours: int,
    stats: dict[str, int],
    items: list[dict[str, Any]],
) -> str:
    counts = count_statuses(items)
    lines = [
        f"# PyTorch Korea 데일리 AI 브리핑 ({date_str})",
        "",
        f"> 수집 기준: 최근 {lookback_hours}시간 이내 최초 작성 글 (`created_at` 기준)",
        f"> 실행 요약: 전체 스캔 {stats['scanned']}건 | 필터 제외 {stats['skipped_old'] + stats['skipped_pinned'] + stats['skipped_category']}건 | 브리핑 대상 {len(items)}건",
        f"> 검수 결과: `PASS` {counts['PASS']}건 | `CHECK NEEDED` {counts['CHECK NEEDED']}건 | `FALLBACK`(AI 요약 아님) {counts['FALLBACK']}건",
        "",
        "---",
        "",
    ]
    if counts["FALLBACK"]:
        lines.extend(
            [
                "> ⚠️ 이 브리핑에는 AI가 쓰지 않은 규칙 기반 대체 요약이 섞여 있습니다. `FALLBACK` 항목은 원문 앞부분을 잘라 붙인 것입니다.",
                "",
            ]
        )

    if not items:
        lines.append("최근 24시간 이내에 조건에 맞는 신규 글이 없습니다.")
        return "\n".join(lines) + "\n"

    for idx, item in enumerate(items, start=1):
        post = item["post"]
        lines.extend(
            [
                f"## {idx}. [{post['category']}] {post['title']}",
                f"- **작성 시각**: {post['created_at_kst']} KST | **조회수**: {post['views']} | **좋아요**: {post['like_count']} | **검수 상태**: `{item['status']}` | **요약 방식**: `{item['mode']}`",
                f"- **원문 링크**: {post['url']}",
                "",
                item["summary"],
                "",
            ]
        )
        if item["qc_issues"]:
            lines.append(f"> ⚠️ 품질 검수 알림: {', '.join(item['qc_issues'])}")
            lines.append("")

    return "\n".join(lines)


def send_slack_notification(webhook_url: str, date_str: str, items: list[dict[str, Any]]) -> None:
    counts = count_statuses(items)
    header = (
        f"*PyTorch Korea 데일리 AI 브리핑 ({date_str})* — 신규 글 {len(items)}건\n"
        f"검수: PASS {counts['PASS']} / CHECK NEEDED {counts['CHECK NEEDED']} / FALLBACK {counts['FALLBACK']}\n"
    )
    body_lines = [
        f"• <{item['post']['url']}|[{item['post']['category']}] {item['post']['title']}>"
        for item in items
    ]
    payload = {"text": header + "\n".join(body_lines)}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10):
        pass


def append_run_log(log_path: Path, record: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="PyTorch Korea AI Briefing Automation")
    parser.add_argument("--config", default="config.json", help="설정 파일 경로")
    parser.add_argument("--hours", type=int, default=None, help="수집 기간(시간) 오버라이드")
    parser.add_argument("--dry-run", action="store_true", help="LLM API 호출 없이 테스트 실행")
    args = parser.parse_args()

    start_ts = time.time()
    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")
    config = load_config(base_dir / args.config)

    lookback_hours = args.hours if args.hours is not None else int(config.get("lookback_hours", 24))
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)
    date_str = now_kst.strftime("%Y-%m-%d")

    api_key_env = config.get("llm", {}).get("api_key_env", "GEMINI_API_KEY")
    api_key = os.getenv(api_key_env)
    slack_webhook = os.getenv("SLACK_WEBHOOK_URL")

    posts, stats = fetch_recent_posts(config, now_utc, lookback_hours)

    llm_cfg = config.get("llm", {})
    concurrency = max(1, int(llm_cfg.get("concurrency", 1)))
    interval_sec = float(llm_cfg.get("request_interval_sec", 0.0))

    def _process(post: dict[str, Any]) -> dict[str, Any]:
        res = summarize_with_qc(post, config, api_key, args.dry_run)
        print(f"  - [{post['id']}] {res['status']} ({res['mode']})", flush=True)
        return {"post": post, **res}

    if concurrency == 1:
        items = []
        for idx, post in enumerate(posts):
            if idx > 0 and interval_sec > 0 and not args.dry_run:
                time.sleep(interval_sec)
            items.append(_process(post))
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            items = list(pool.map(_process, posts))

    markdown = render_markdown(date_str, lookback_hours, stats, items)
    output_dir = base_dir / config.get("output_dir", "briefings")
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{date_str}.md"
    output_path.write_text(markdown, encoding="utf-8")

    slack_status = "skipped"
    if slack_webhook and not args.dry_run and items:
        try:
            send_slack_notification(slack_webhook, date_str, items)
            slack_status = "sent"
        except Exception as exc:
            slack_status = f"failed: {exc}"

    duration_sec = round(time.time() - start_ts, 2)
    counts = count_statuses(items)
    log_record = {
        "run_at_kst": now_kst.isoformat(),
        "date": date_str,
        "lookback_hours": lookback_hours,
        "dry_run": args.dry_run,
        "api_key_present": bool(api_key),
        "stats": stats,
        # qc_passed: AI 요약이 검수를 통과한 건수만. 대체 요약(fallback)은 여기 들어가지 않는다.
        "qc_passed": counts["PASS"],
        "qc_failed": counts["CHECK NEEDED"] + counts["FALLBACK"],
        "check_needed": counts["CHECK NEEDED"],
        "fallback": counts["FALLBACK"],
        "qc_warnings": [
            {"post_id": i["post"]["id"], "status": i["status"], "mode": i["mode"], "issues": i["qc_issues"]}
            for i in items
            if i["qc_issues"]
        ],
        "slack_status": slack_status,
        "output_file": str(output_path.relative_to(base_dir)),
        "duration_sec": duration_sec,
    }
    append_run_log(base_dir / config.get("log_file", "logs/run_history.jsonl"), log_record)

    print(f"[완료] 브리핑 생성: {output_path}")
    print(
        f"[요약] 대상 {len(items)}건 | PASS {counts['PASS']} | CHECK NEEDED {counts['CHECK NEEDED']} "
        f"| FALLBACK {counts['FALLBACK']} | 소요 {duration_sec}s"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
