"""② 요약: 글 1건씩 Claude API 를 호출하고, ③ 자동 검수 결과로 상태를 정한다."""

from __future__ import annotations

import json
import time

import anthropic

from .fetch import Post
from .qc import CHECK, FAIL, PASS, check_format, numbers_missing_from_source

SYSTEM_PROMPT = (
    "당신은 AI/ML 엔지니어를 위한 기술 브리핑 에디터입니다. "
    "파이토치 한국 사용자 모임 게시글을 읽고 한국어로 핵심 요점만 뽑습니다.\n"
    "- 요점은 2~4개, 각 요점은 한 문장으로 씁니다.\n"
    "- 첫 요점은 무엇에 관한 글인지, 나머지는 주요 특징이나 실무에서 참고할 점입니다.\n"
    "- 숫자는 원문에 적힌 그대로 씁니다. 단위를 바꾸거나 반올림하지 않습니다.\n"
    "- 원문에 없는 내용은 쓰지 않습니다. 인사말이나 제목 반복은 쓰지 않습니다."
)

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"bullets": {"type": "array", "items": {"type": "string"}}},
    "required": ["bullets"],
    "additionalProperties": False,
}

# 남은 글도 똑같이 실패할 오류: 즉시 멈추고 실행을 '실패'로 끝낸다 (DESIGN.md 6장).
# EnforcedSpendLimitReachedError 는 RateLimitError 의 하위 클래스라 RateLimitError 보다 먼저 잡는다.
FATAL_ERRORS = (
    anthropic.AuthenticationError,          # 401 키가 틀림
    anthropic.PermissionDeniedError,        # 403 권한 없음
    anthropic.PaymentRequiredError,         # 402 결제·크레딧 문제
    anthropic.EnforcedSpendLimitReachedError,  # 429 중 월 사용 한도 도달
    anthropic.NotFoundError,                # 404 모델 이름이 틀림
)


class FatalAPIError(Exception):
    """이후 글도 요약할 수 없는 오류."""


def build_user_message(post: Post) -> str:
    return f"[카테고리] {post.category}\n[제목] {post.title}\n[본문]\n{post.body}"


def request_summary(client: anthropic.Anthropic, post: Post, claude_cfg: dict) -> tuple[list[str] | None, str]:
    """Claude 에 한 번 요청한다. (요점 목록, 실패 사유) 를 돌려준다. 요점이 None 이면 실패."""
    try:
        response = client.messages.create(
            model=claude_cfg["model"],
            max_tokens=claude_cfg["max_tokens"],
            thinking={"type": "disabled"},
            output_config={
                "effort": claude_cfg.get("effort", "low"),
                "format": {"type": "json_schema", "schema": SUMMARY_SCHEMA},
            },
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": build_user_message(post)}],
        )
    except FATAL_ERRORS as exc:
        raise FatalAPIError(f"{type(exc).__name__} ({exc.status_code})") from exc
    except anthropic.RateLimitError:
        return None, "요청 한도 초과(429), 재시도 후에도 실패"
    except anthropic.APIStatusError as exc:
        return None, f"API 오류 {exc.status_code} ({type(exc).__name__})"
    except anthropic.APIConnectionError as exc:
        return None, f"연결 오류 ({type(exc).__name__})"

    if response.stop_reason == "refusal":
        return None, "AI가 요약을 거절함"
    if response.stop_reason == "max_tokens":
        return None, "응답이 길이 한도에서 잘림"
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        bullets = [b.strip() for b in json.loads(text)["bullets"] if b.strip()]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, "응답 형식을 읽을 수 없음"
    return bullets, ""


def summarize_post(client: anthropic.Anthropic, post: Post, cfg: dict) -> dict:
    """글 1건을 요약하고 검수 상태를 붙인다. FatalAPIError 는 그대로 올려 보낸다."""
    claude_cfg, qc = cfg["claude"], cfg["qc"]
    base = {"id": post.id, "title": post.title, "url": post.url, "category": post.category,
            "created_at_kst": post.created_at_kst, "bullets": [], "issues": [], "attempts": 0}

    if post.body_error or not post.body:
        return {**base, "status": FAIL, "issues": [post.body_error or "본문이 비어 있음"]}

    issues: list[str] = []
    for attempt in (1, 2):  # 형식 검사에 걸리면 1회 다시 요청한다
        bullets, error = request_summary(client, post, claude_cfg)
        base["attempts"] = attempt
        if bullets is None:
            return {**base, "status": FAIL, "issues": [error]}
        issues = check_format(bullets, qc)
        if not issues:
            break
    else:
        return {**base, "status": CHECK, "bullets": bullets, "issues": issues}

    if qc.get("check_numbers_in_source", True):
        missing = numbers_missing_from_source(bullets, f"{post.title} {post.body}")
        if missing:  # 다시 요청하지 않고 사람에게 넘긴다
            return {**base, "status": CHECK, "bullets": bullets,
                    "issues": [f"원문에 없는 숫자: {', '.join(missing)}"]}

    return {**base, "status": PASS, "bullets": bullets}


def summarize_all(client: anthropic.Anthropic, posts: list[Post], cfg: dict) -> tuple[list[dict], str]:
    """모든 글을 1건씩 요약한다. 치명적 오류가 나면 남은 글은 '요약 실패'로 채우고 사유를 돌려준다."""
    results: list[dict] = []
    fatal = ""
    interval = float(cfg["claude"].get("request_interval_sec", 1.0))
    for i, post in enumerate(posts):
        if fatal:
            results.append(_skipped(post, f"앞선 치명적 오류로 중단: {fatal}"))
            continue
        try:
            results.append(summarize_post(client, post, cfg))
        except FatalAPIError as exc:
            fatal = str(exc)
            results.append(_skipped(post, f"치명적 오류: {fatal}"))
        if i < len(posts) - 1 and not fatal:
            time.sleep(interval)
    return results, fatal


def _skipped(post: Post, reason: str) -> dict:
    return {"id": post.id, "title": post.title, "url": post.url, "category": post.category,
            "created_at_kst": post.created_at_kst, "bullets": [], "issues": [reason],
            "attempts": 0, "status": FAIL}
