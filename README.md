# ETC26 Asymptotically Rich

**Jane Street ETC Seoul 2026** 참가 봇.
사전에 인프라(통신·전략·리스크·모니터링)를 완성해 두고, 당일 명세서를 받자마자 `ExchangeAdapter` 한 개만 갈아끼워 즉시 라이브 투입한다.

> **1단계(사전)** = 본 리포지토리. Bond 전략 + Mock 거래소까지.
> **2단계(예정)** = ETF Arbitrage / ADR Arbitrage / Market Making / Momentum / Mean Reversion.

---

## 1. 5분 Quick Start

```bash
# 1) clone & enter
git clone https://github.com/<GITHUB_USERNAME>/<REPO_NAME>.git
cd <REPO_NAME>

# 2) 의존성 설치 (가상환경 권장)
python -m venv .venv
.\.venv\Scripts\activate   # Windows
# source .venv/bin/activate # macOS/Linux
pip install -r requirements.txt

# 3) Mock 거래소로 로컬 실행 (대시보드 표시)
python src/main.py --mock --duration 30

# 4) 테스트
python -m pytest tests/ -v
```

성공 신호: 30초 후 `Recent fills`에 BOND BUY/SELL이 번갈아 쌓이고, `PnL` 패널의 Realized가 양수.

---

## 2. 디렉토리 구조

```
ETC26_Asymptotically_Rich/
├── CLAUDE.md            # AI 협업 규약 (코딩 스타일·아키텍처 결정)
├── README.md            # 본 문서
├── config.yaml          # ★ 모든 튜너블 (가중치·limit·fair price). 핫 리로드.
├── requirements.txt
├── pytest.ini
├── conftest.py
├── src/
│   ├── main.py          # 진입점. --mock / --tcp / --rest로 어댑터 선택
│   ├── core/
│   │   ├── order_book.py        # 호가창 상태
│   │   ├── position_tracker.py  # 포지션·평균단가·realized/unrealized PnL
│   │   └── risk_guard.py        # position/rate limit + kill switch
│   ├── exchange/
│   │   ├── adapter.py           # ★ ExchangeAdapter ABC (당일 안 바뀜)
│   │   └── mock_exchange.py     # 가짜 거래소 (개발/테스트용)
│   ├── strategies/
│   │   ├── base.py              # Strategy ABC + Intent dataclass
│   │   ├── bond.py              # Fair price ± delta 평균회귀
│   │   └── ensemble.py          # Intent 가중평균 → 주문 발행
│   └── monitor/
│       ├── logger.py            # JSONL timestamp 덤프
│       └── dashboard.py         # rich 기반 실시간 터미널 대시보드
└── tests/
    └── test_smoke.py            # Mock 끝까지 굴러가는지
```

---

## 3. 팀 분업 (대회 당일)

| 담당 | 영역 | 만지는 파일 |
|------|---|---|
| **A (Adapter)** | 명세서 → 새 어댑터 작성 | `src/exchange/<contest>_adapter.py` 신규 |
| **B (Strategy)** | 전략 추가/튜닝 | `src/strategies/*.py`, `config.yaml`의 strategies/assets |
| **C (Risk/Ops)** | limit·rate·kill switch 모니터링 | `config.yaml`의 risk, 로그 파일 분석 |

> *모든 작업자가 동시에 만질 때*: 한 파일은 한 사람이 잡고, 다른 사람은 git pull → 코드 리뷰 후 머지. 한 파일 300줄 이하 원칙 덕에 충돌은 거의 없을 것.

---

## 4. 당일 — 새 어댑터 짜는 방법 (step-by-step)

명세서를 받으면 보통 다음 정보가 주어진다: 통신 프로토콜(TCP JSON / WebSocket / REST), 메시지 스키마, 자산 목록, 주문 룰, rate limit.

### Step 4-1. 새 파일 생성
`src/exchange/contest_adapter.py` (또는 `etc26_adapter.py`)를 만든다.

### Step 4-2. ABC 구현
`src/exchange/adapter.py`의 `ExchangeAdapter`를 상속해 8개 메서드 + 6개 콜백 등록을 모두 구현한다:
- `connect()` / `disconnect()` / `run()` (생명주기)
- `place_order()` / `cancel_order()` / `cancel_all()` (주문)
- `on_book_update()` / `on_trade()` / `on_fill()` / `on_ack()` / `on_reject()` / `on_tick()` (콜백 등록)
- `assets` 프로퍼티

### Step 4-3. 메시지 → 표준 dataclass 변환
거래소가 보내주는 JSON/바이너리를 `BookUpdate` / `TradeEvent` / `FillEvent` / `AckEvent` / `RejectEvent`로 매핑한다. 이 변환만 잘 되면 전략 코드는 한 줄도 안 바꿔도 된다.

### Step 4-4. 메인에 등록
`src/main.py`의 `build_adapter()`에 분기 한 줄 추가:
```python
if args.contest:
    return ContestAdapter(host=args.host, port=args.port, ...)
```
그리고 argparse에 `--contest` 플래그 추가.

### Step 4-5. 검증
```bash
python src/main.py --contest --host <h> --port <p> --duration 60
```
60초 굴려 fill이 나오고, `logs/events_*.jsonl`에 합리적인 메시지가 쌓이는지 확인.

> **반드시**: 본 격투 전에 `config.yaml`의 fair_price·position_limit·tick_size를 명세서 값으로 갱신.

---

## 5. 흔한 함정 — 체크리스트

대회 당일에 한 번씩 봐야 살아남는다.

- [ ] **Broken pipe / connection reset** — 네트워크 끊김. 어댑터에 자동 재연결 + 재연결 후 모든 미체결 주문이 거래소에 살아 있는지 확인.
- [ ] **Rate limit 초과** — `config.yaml`의 `rate_limit_per_sec`을 거래소 한도보다 5~10% 낮게. 우리 기본값 45/sec.
- [ ] **Position 폭주** — `risk.position_limits_override`로 자산별 절대 한도. fill만 들어오고 반대편 호가가 안 나가면 한쪽 방향으로 쌓인다.
- [ ] **막판 deploy 금지** — 종료 30분 전부터는 코드 수정 금지. 가중치만 `config.yaml` hot reload로.
- [ ] **시계 / 타임스탬프 혼동** — 로컬 시간 vs 거래소 시간. 모든 로깅은 `time.time()` 사용 (UTC epoch).
- [ ] **Stale order** — 우리가 너무 오래 호가를 안 갱신하면 시장이 우리를 정확히 노린다. `refresh_ms` 너무 크게 두지 말 것.
- [ ] **Float precision** — 가격 비교 시 `==` 대신 `tick_size` 단위 라운딩 후 비교.
- [ ] **Kill switch 한 번 더 확인** — Ctrl+C 또는 `config.yaml`에서 `global_kill_switch: true`로 즉시 정지 → 미체결 취소 → 시장가 청산까지 자동 발동. 처음 띄울 때 이 흐름이 동작하는지 mock으로 미리 한 번.
- [ ] **로그 디스크 가득** — 8시간 돌리면 GB 단위. 시작 전에 `logs/` 비우고 디스크 여유 확인.

---

## 6. 1단계 vs 2단계

| 항목 | 1단계 (현재) | 2단계 (예정) |
|---|---|---|
| 어댑터 | Mock | Mock + 당일 어댑터 |
| 전략 | Bond (fair±delta) | + ETF Arbitrage / ADR Arbitrage / MM / Momentum / Mean Reversion |
| Ensemble | 가중평균 가격·수량 | + (BUY/SELL net 상쇄, hedge 패어링) |
| 대시보드 | 4개 패널 | + sparkline / regime indicator |
| 백테스트 | (없음) | + 과거 로그로 재생 |

---

## 7. 첫 GitHub push

```bash
# 0) 프로젝트 루트에서
cd "<프로젝트 루트>"

# 1) git 초기화
git init
git branch -M main

# 2) .gitignore 작성 (이미 있다면 skip)
@'
__pycache__/
*.py[cod]
.venv/
.pytest_cache/
logs/
*.jsonl
.DS_Store
'@ | Out-File -Encoding utf8 .gitignore

# 3) 첫 커밋
git add CLAUDE.md README.md config.yaml requirements.txt pytest.ini conftest.py src tests
git commit -m "feat: 1단계 봇 인프라 (Bond 전략 + Mock 거래소)"

# 4) GitHub remote 추가 — <GITHUB_USERNAME>, <REPO_NAME> 채워 넣기
git remote add origin https://github.com/<GITHUB_USERNAME>/<REPO_NAME>.git

# 5) push
git push -u origin main
```

> **Bash/Linux/macOS**라면 `@'…'@ | Out-File` 대신 `cat > .gitignore <<'EOF' … EOF` 사용.

---

## 8. 라이선스 / 기여

내부 팀 사용. 외부 공개는 대회 종료 후 결정.

문제·아이디어는 GitHub Issues 또는 팀 슬랙.
