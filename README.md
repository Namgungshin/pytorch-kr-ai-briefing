# PyTorch Korea 데일리 AI 요약 브리핑 자동화

파이토치 한국 사용자 모임([discuss.pytorch.kr](https://discuss.pytorch.kr))의 최근 24시간 신규 게시글을 매일 오전 9시(KST)에 자동 수집·필터링하고, Gemini API로 3줄 요약한 뒤 **자동 품질 검수(QC)**를 거쳐 마크다운 브리핑과 운영 로그를 발행하는 파이프라인입니다.

> **외부 패키지 설치 없음**: Python 표준 라이브러리만으로 동작하여 실행 속도가 빠르고 의존성 충돌이 없습니다.

---

## 파이프라인 구조

```mermaid
flowchart LR
    A["GitHub Actions<br/>(매일 09:00 KST)"] --> B["Discourse JSON 수집<br/>(categories + latest)"]
    B --> C["필터링<br/>(created_at 24h / 카테고리 / 공지 제외)"]
    C --> D["Gemini API 요약<br/>(실패 시 재시도)"]
    D --> E["자동 품질 검수(QC)<br/>(길이·불릿·금지어 검증)"]
    E --> F["briefings/YYYY-MM-DD.md<br/>+ logs/run_history.jsonl"]
    E -. 선택 .-> G["Slack Webhook 알림"]
```

---

## 운영·품질 관리 설계 포인트

1. **설정과 코드의 분리 (`config.json`)**
   - 수집 기간(`lookback_hours`), 제외 카테고리(`exclude_categories`), LLM 모델명·온도, 품질 검수 기준을 JSON 파일로 분리해 코드 수정 없이 운영 정책을 조정할 수 있습니다.
2. **자동 품질 검수(QC) 및 재시도**
   - AI 요약 결과가 기준(최소/최대 글자 수, 불릿 개수, 오류/거절 문구 포함 여부)을 통과하지 못하면 자동 재시도하고, 최종 실패 시 `CHECK NEEDED` 배지와 경고를 기록합니다.
3. **구조화된 운영 로그 (`logs/run_history.jsonl`)**
   - 매 실행마다 스캔 건수, 필터 제외 건수, 본문 수집 오류, QC 통과/실패 건수, 소요 시간을 JSONL로 누적해 운영 상태를 모니터링할 수 있습니다.

---

## 파일 구성

| 파일 | 역할 |
| --- | --- |
| `config.json` | 수집 주기, 제외 카테고리, LLM 및 품질 검수 기준 설정 |
| `main.py` | 수집 → 필터 → 요약 → QC → 마크다운/로그 생성 메인 스크립트 |
| `.github/workflows/daily-briefing.yml` | 매일 KST 09:00 자동 실행 + 수동 실행 + 자동 커밋 워크플로우 |
| `briefings/` | 날짜별 생성된 마크다운 브리핑 저장소 |
| `logs/run_history.jsonl` | 실행 이력·오류·품질 검수 로그 |

---

## 로컬 실행 방법

```bash
# 1) API 키 없이 파이프라인 동작 테스트 (규칙 기반 fallback 요약)
python3 main.py --dry-run

# 2) Gemini API 키를 연결해 실제 AI 요약 실행
export GEMINI_API_KEY="여기에_발급받은_키"
python3 main.py

# 3) 최근 72시간 글까지 모아서 테스트
python3 main.py --hours 72
```

---

## GitHub Actions 자동 실행 설정 (무료)

1. GitHub에 새 저장소(Public 또는 Private)를 만들고 이 폴더를 푸시합니다.
2. Google AI Studio에서 무료 `GEMINI_API_KEY`를 발급받습니다.
3. GitHub 저장소의 **Settings → Secrets and variables → Actions → New repository secret**에서:
   - Name: `GEMINI_API_KEY`
   - Secret: 발급받은 API 키 입력
   - *(선택)* 슬랙 알림도 받고 싶다면 `SLACK_WEBHOOK_URL` 추가
4. **Actions** 탭 → **Daily PyTorch Korea AI Briefing** → **Run workflow**로 수동 테스트를 1회 실행합니다.
5. 이후 매일 오전 9시(KST)마다 자동으로 `briefings/`와 `logs/`가 커밋됩니다.

---

## 운영 트러블슈팅 & 개선 기록

| 날짜 | 발견한 문제 | 원인 분석 | 개선 조치 |
| --- | --- | --- | --- |
| 2026-12-06 | 오래된 게시글(예: 분실물 문의 등)이 신규 브리핑에 섞임 | Discourse `latest.json`이 최초 작성 시각이 아니라 최근 댓글 시각(`last_posted_at`) 기준으로 정렬됨 | `created_at` 기준 24시간 필터와 `exclude_categories` 설정을 도입해 신규 기술 글만 선별 |
| 2026-12-06 | Gemini API 호출 시 `HTTP 402` 크레딧 소진 오류 발생 | 단일 LLM 벤더에 종속되어 장애 시 자동화 전체가 폴백 상태로만 동작 | `config.json` 기반 멀티 프로바이더(Gemini / OpenAI 호환 API) 구조로 확장해 EXAONE API(`k-exaone_v2.5`)로 즉시 전환 |
| 2026-12-06 | EXAONE 병렬 호출 시 `HTTP 429` 및 요약 길이 0건(빈 출력) 발생 | ① API 동시 요청 제한 초과, ② 추론 모델의 `reasoning_tokens`가 `max_tokens(1500)`을 모두 소진 | `concurrency: 1` + `request_interval_sec: 1.0`으로 순차 제어하고 `reasoning_effort: "low"`, `max_tokens: 2500` 적용 → **QC 4/4건 통과** |
