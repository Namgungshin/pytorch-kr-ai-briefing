"""③ 자동 검수: 형식 검사와 숫자 대조 검사.

자동 검수가 보는 것은 '형식'과 '요약 속 숫자가 원문에 있는지' 두 가지뿐이다.
요약의 뜻이 원문과 맞는지는 사람이 본다 (docs/DESIGN.md 5장).
"""

from __future__ import annotations

import re

PASS = "통과"
CHECK = "확인 필요"
FAIL = "요약 실패"
STATUSES = (PASS, CHECK, FAIL)

NUMBER_PATTERN = re.compile(r"\d+(?:[.,]\d+)*")


def check_format(bullets: list[str], qc: dict) -> list[str]:
    """형식 문제 목록을 돌려준다. 빈 목록이면 통과."""
    issues: list[str] = []
    n = len(bullets)
    if n < qc["min_bullets"] or n > qc["max_bullets"]:
        issues.append(f"요점 개수 {n}개 (기준 {qc['min_bullets']}~{qc['max_bullets']}개)")
    for i, b in enumerate(bullets, 1):
        length = len(b.strip())
        if length < qc["min_bullet_chars"]:
            issues.append(f"{i}번 요점이 너무 짧음 ({length}자)")
        elif length > qc["max_bullet_chars"]:
            issues.append(f"{i}번 요점이 너무 김 ({length}자)")
    joined = " ".join(bullets)
    for phrase in qc.get("forbidden_phrases", []):
        if phrase in joined:
            issues.append(f"금지 문구 포함: '{phrase}'")
    return issues


def normalize_number(token: str) -> str:
    """'1,500' -> '1500'. 소수점은 그대로 둔다."""
    return re.sub(r",(?=\d{3}\b)", "", token)


def numbers_missing_from_source(bullets: list[str], source: str) -> list[str]:
    """요약에 나온 숫자 중 원문(제목+본문)에 없는 것을 돌려준다.

    '262,144'를 '262K'로 바꿔 쓴 경우처럼 단위 변환도 걸린다.
    규칙을 늘리지 않고 사람에게 넘기기로 했다 (DESIGN.md D4).
    """
    in_source = {normalize_number(n) for n in NUMBER_PATTERN.findall(source)}
    missing: list[str] = []
    for token in NUMBER_PATTERN.findall(" ".join(bullets)):
        num = normalize_number(token)
        if num not in in_source and num not in missing:
            missing.append(num)
    return missing


def count_statuses(items: list[dict]) -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    for it in items:
        counts[it["status"]] += 1
    return counts
