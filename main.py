"""PyTorch KR 데일리 AI 브리핑: 수집 → 요약 → 자동 검수 → 브리핑 작성 → 기록.

실행: python main.py [--hours 24]
설계: docs/DESIGN.md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import anthropic

from briefing.fetch import KST, fetch_recent_posts
from briefing.qc import CHECK, FAIL, PASS, count_statuses
from briefing.report import append_log, build_log_record, render_markdown
from briefing.summarize import summarize_all

ROOT = Path(__file__).resolve().parent


def load_dotenv(path: Path) -> None:
    """로컬 실행용: .env 의 KEY=VALUE 를 환경 변수로 읽는다 (이미 있는 값은 덮지 않음)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env")
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

    parser = argparse.ArgumentParser(description="PyTorch KR 데일리 AI 브리핑")
    parser.add_argument("--hours", type=int, default=cfg.get("lookback_hours", 24), help="수집 기간(시간)")
    args = parser.parse_args(argv)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY 가 없습니다. .env 또는 GitHub Secrets 에 등록하세요.", file=sys.stderr)
        return 1

    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)
    date_kst = now_kst.strftime("%Y-%m-%d")
    model = cfg["claude"]["model"]

    posts, stats = fetch_recent_posts(cfg, now_utc, args.hours)
    print(f"수집: 최근 글 {stats.scanned}건 중 {stats.selected}건 선택")

    client = anthropic.Anthropic(max_retries=int(cfg["claude"].get("max_retries", 1)))
    items, fatal = summarize_all(client, posts, cfg)
    counts = count_statuses(items)

    # 글이 있는데 AI 요약을 하나도 못 받았거나 치명적 오류가 났으면 실행을 '실패'로 끝낸다.
    got_any_summary = counts[PASS] + counts[CHECK] > 0
    exit_code = 1 if fatal or (items and not got_any_summary) else 0

    out_path = ROOT / cfg["output_dir"] / f"{date_kst}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(date_kst, items, model, args.hours, fatal), encoding="utf-8")

    append_log(ROOT / cfg["log_file"], build_log_record(
        now_kst.strftime("%Y-%m-%d %H:%M:%S"), date_kst, model, stats.as_dict(), items, fatal, exit_code))

    print(f"검수: 통과 {counts[PASS]} · 확인 필요 {counts[CHECK]} · 요약 실패 {counts[FAIL]}")
    print(f"브리핑: {out_path.relative_to(ROOT)}")
    if fatal:
        print(f"치명적 오류: {fatal}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
