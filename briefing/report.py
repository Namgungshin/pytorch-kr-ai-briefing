"""④ 마크다운 브리핑 작성, ⑤ 실행 기록 1줄 추가."""

from __future__ import annotations

import json
from pathlib import Path

from .qc import CHECK, FAIL, PASS, count_statuses

BADGE = {PASS: "✅ 통과", CHECK: "⚠️ 확인 필요", FAIL: "❌ 요약 실패"}


def render_markdown(date_kst: str, items: list[dict], model: str, lookback_hours: int, fatal: str = "") -> str:
    c = count_statuses(items)
    lines = [
        f"# PyTorch KR 데일리 AI 브리핑 ({date_kst})",
        "",
        f"- 대상: 지난 {lookback_hours}시간 동안 discuss.pytorch.kr 에 새로 올라온 글 {len(items)}건",
        f"- 요약 모델: `{model}`",
        f"- 자동 검수: 통과 {c[PASS]} · 확인 필요 {c[CHECK]} · 요약 실패 {c[FAIL]}",
        "- 자동 검수는 형식과 숫자만 봅니다. 요약의 뜻이 원문과 맞는지는 원문 링크로 확인하세요.",
        "",
    ]
    if fatal:
        lines += [f"> ❌ 실행 중 치명적 오류로 요약을 멈췄습니다: {fatal}", ""]
    if not items:
        lines += ["새로 올라온 글이 없습니다.", ""]
    for n, it in enumerate(items, 1):
        lines += [
            f"## {n}. {it['title']}",
            "",
            f"`{it['category']}` · {it['created_at_kst']} · [원문]({it['url']}) · {BADGE[it['status']]}",
            "",
        ]
        lines += [f"- {b}" for b in it["bullets"]]
        if it["issues"]:
            if it["bullets"]:
                lines.append("")
            lines.append(f"> {BADGE[it['status']]} 사유: {'; '.join(it['issues'])}")
        lines.append("")
    return "\n".join(lines)


def build_log_record(run_at_kst: str, date_kst: str, model: str, fetch_stats: dict, items: list[dict], fatal: str, exit_code: int) -> dict:
    c = count_statuses(items)
    return {
        "run_at_kst": run_at_kst,
        "date_kst": date_kst,
        "model": model,
        "fetch": fetch_stats,
        "pass": c[PASS],
        "check_needed": c[CHECK],
        "failed": c[FAIL],
        "fatal_error": fatal or None,
        "exit_code": exit_code,
        "items": [
            {"id": it["id"], "status": it["status"], "attempts": it["attempts"], "issues": it["issues"]}
            for it in items
        ],
    }


def append_log(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
