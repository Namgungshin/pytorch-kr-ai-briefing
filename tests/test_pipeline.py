"""인터넷·API 없이 돌아가는 테스트. 가짜 Claude 클라이언트로 상태 판정 규칙을 확인한다."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from briefing import summarize as S
from briefing.fetch import Post, fetch_recent_posts
from briefing.qc import CHECK, FAIL, PASS, check_format, numbers_missing_from_source
from briefing.report import render_markdown

CFG = json.loads(open("config.json", encoding="utf-8").read())
CFG["claude"]["request_interval_sec"] = 0


def make_post(body="PyTorch 2.6 출시 소식입니다. 학습 속도가 1,500 스텝 기준 12% 빨라졌습니다.", **kw):
    return Post(id=kw.get("id", 1), title=kw.get("title", "PyTorch 2.6 출시"), category="소식",
                url="https://discuss.pytorch.kr/t/x/1", created_at_kst="2026-12-07 08:00",
                body=body, body_error=kw.get("body_error", ""))


def reply(bullets=None, stop_reason="end_turn", raw=None):
    text = raw if raw is not None else json.dumps({"bullets": bullets}, ensure_ascii=False)
    return SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=text)])


class FakeClient:
    """미리 정한 응답(또는 예외)을 순서대로 돌려준다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0
        self.messages = self

    def create(self, **kwargs):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def api_error(cls, status):
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("err", response=httpx2.Response(status, request=req), body=None)


GOOD = ["PyTorch 2.6 출시를 알리는 글입니다.", "1,500 스텝 기준 학습 속도가 12% 빨라졌습니다."]


# ── 형식·숫자 검사 ──────────────────────────────────────────

def test_format_ok():
    assert check_format(GOOD, CFG["qc"]) == []


def test_format_too_few_bullets():
    assert any("요점 개수" in i for i in check_format(["하나뿐인 요점입니다."], CFG["qc"]))


def test_numbers_with_commas_match():
    assert numbers_missing_from_source(["1500 스텝"], "1,500 스텝") == []


def test_unit_conversion_is_flagged():  # DESIGN.md D4: 262K 는 사람에게 넘긴다
    assert numbers_missing_from_source(["컨텍스트 262K"], "컨텍스트 262,144 토큰") == ["262"]


# ── 상태 판정 ────────────────────────────────────────────

def test_pass():
    r = S.summarize_post(FakeClient(reply(GOOD)), make_post(), CFG)
    assert r["status"] == PASS and r["issues"] == []


def test_made_up_number_is_check_without_retry():
    client = FakeClient(reply(["PyTorch 2.6 출시를 알리는 글입니다.", "학습 속도가 30% 빨라졌습니다."]))
    r = S.summarize_post(client, make_post(), CFG)
    assert r["status"] == CHECK and "30" in r["issues"][0]
    assert client.calls == 1


def test_format_fail_retries_once_then_pass():
    client = FakeClient(reply(["짧음"]), reply(GOOD))
    r = S.summarize_post(client, make_post(), CFG)
    assert r["status"] == PASS and client.calls == 2


def test_format_fail_twice_is_check():
    client = FakeClient(reply(["짧음"]), reply(["짧음"]))
    r = S.summarize_post(client, make_post(), CFG)
    assert r["status"] == CHECK and client.calls == 2


def test_truncated_response_is_fail():
    r = S.summarize_post(FakeClient(reply(raw='{"bullets": ["잘린', stop_reason="max_tokens")), make_post(), CFG)
    assert r["status"] == FAIL and "잘림" in r["issues"][0]


def test_refusal_is_fail():
    r = S.summarize_post(FakeClient(reply(raw="", stop_reason="refusal")), make_post(), CFG)
    assert r["status"] == FAIL


def test_body_error_skips_api():
    client = FakeClient()
    r = S.summarize_post(client, make_post(body="", body_error="본문 수집 실패: URLError"), CFG)
    assert r["status"] == FAIL and client.calls == 0


def test_rate_limit_fails_only_that_post():
    client = FakeClient(api_error(anthropic.RateLimitError, 429), reply(GOOD))
    items, fatal = S.summarize_all(client, [make_post(id=1), make_post(id=2)], CFG)
    assert [i["status"] for i in items] == [FAIL, PASS] and fatal == ""


@pytest.mark.parametrize("cls,status", [
    (anthropic.AuthenticationError, 401),
    (anthropic.PaymentRequiredError, 402),
])
def test_fatal_error_stops_remaining(cls, status):
    client = FakeClient(api_error(cls, status))
    items, fatal = S.summarize_all(client, [make_post(id=1), make_post(id=2), make_post(id=3)], CFG)
    assert fatal and client.calls == 1
    assert all(i["status"] == FAIL for i in items)


# ── 수집 ──────────────────────────────────────────────────

def test_fetch_filters_old_pinned_and_category():
    pages = {
        "categories.json": {"category_list": {"categories": [{"id": 1, "name": "소식"}, {"id": 2, "name": "자유게시판"}]}},
        "latest.json": {"topic_list": {"topics": [
            {"id": 10, "title": "새 글", "category_id": 1, "created_at": "2026-12-07T00:00:00Z", "slug": "a"},
            {"id": 11, "title": "오래된 글(새 댓글)", "category_id": 1, "created_at": "2026-12-01T00:00:00Z"},
            {"id": 12, "title": "고정글", "category_id": 1, "created_at": "2026-12-07T00:00:00Z", "pinned": True},
            {"id": 13, "title": "잡담", "category_id": 2, "created_at": "2026-12-07T00:00:00Z"},
        ]}},
        "t/10.json": {"post_stream": {"posts": [{"cooked": "<p>본문 &amp; 내용</p>"}]}},
    }
    get = lambda url: pages[url.split("discuss.pytorch.kr/")[1]]
    posts, stats = fetch_recent_posts(CFG, datetime(2026, 12, 7, 1, tzinfo=timezone.utc), 24, get_json=get)
    assert [p.id for p in posts] == [10]
    assert posts[0].body == "본문 & 내용"
    assert (stats.skipped_old, stats.skipped_pinned, stats.skipped_category) == (1, 1, 1)


# ── 브리핑 ────────────────────────────────────────────────

def test_markdown_shows_counts_and_reasons():
    items = [
        {"id": 1, "title": "A", "url": "u", "category": "c", "created_at_kst": "t", "bullets": GOOD, "issues": [], "attempts": 1, "status": PASS},
        {"id": 2, "title": "B", "url": "u", "category": "c", "created_at_kst": "t", "bullets": [], "issues": ["연결 오류"], "attempts": 1, "status": FAIL},
    ]
    md = render_markdown("2026-12-07", items, "claude-haiku-5-5", 24)
    assert "통과 1 · 확인 필요 0 · 요약 실패 1" in md
    assert "사유: 연결 오류" in md
