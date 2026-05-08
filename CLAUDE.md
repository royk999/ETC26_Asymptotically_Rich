# ETC26 Asymptotically Rich — Claude Code 작업 규약

## 1. 프로젝트 목적

**ETC (Jane Street Electronic Trading Challenge) Seoul 2026** 참가 봇 인프라.

- **대회 일정**: 2026-05-09 (토) 09:00–18:00 KST, 8시간 라이브 봇 대결.
- **환경**: 시뮬레이션 거래소에서 다른 팀 봇과 실시간 매매 경쟁. 대회 도중 코드 핫패치 가능.
- **팀**: 3인. 알고리즘 강함 (백준 플래티넘 / ICPC 본선 / 정올 은상). 퀀트는 처음.
- **언어/런타임**: Python 3.11+.
- **전략적 목표**: 사전에 봇 인프라(통신·전략·리스크·모니터링) 완성. 당일 명세서 받자마자 **`ExchangeAdapter` 한 개만 갈아끼워** 즉시 라이브 투입.

## 2. 디렉토리 구조와 모듈 책임

```
ETC26_Asymptotically_Rich/
├── CLAUDE.md                     # 본 문서 (작업 규약)
├── README.md                     # 사용자 quick start / 분업 가이드
├── requirements.txt              # 의존성
├── config.yaml                   # 모든 튜너블 파라미터
├── src/
│   ├── main.py                   # 진입점. --mock/--tcp/--rest 플래그로 Adapter 선택
│   ├── core/
│   │   ├── order_book.py         # 호가창 상태 관리 (best bid/ask, depth)
│   │   ├── position_tracker.py   # 자산별 position, 평균단가, realized/unrealized PnL
│   │   └── risk_guard.py         # Position limit, rate limit, kill switch
│   ├── exchange/
│   │   ├── adapter.py            # ExchangeAdapter 추상 클래스 (★당일 안 바뀜★)
│   │   └── mock_exchange.py      # 가짜 거래소 (개발/테스트용)
│   ├── strategies/
│   │   ├── base.py               # Strategy 추상 클래스 + Intent dataclass
│   │   ├── bond.py               # Fair price ± delta 전략
│   │   └── ensemble.py           # 여러 전략 Intent를 가중평균 → 최종 주문 결정
│   └── monitor/
│       ├── logger.py             # 모든 송수신 메시지 timestamp 덤프
│       └── dashboard.py          # rich 기반 실시간 터미널 대시보드
└── tests/
    └── test_smoke.py             # Mock exchange로 end-to-end 동작 확인
```

## 3. 당일 변경 vs 사전 고정

| 부분 | 변경 여부 | 비고 |
|------|---|---|
| `exchange/adapter.py` (추상) | **고정** | 인터페이스 절대 안 바뀜 |
| `exchange/mock_exchange.py` | 고정 (테스트용) | 당일 안 씀 |
| `exchange/<contest>_adapter.py` | **당일 신규 작성** | 명세서 보고 1시간 내 구현 |
| `core/*` | 고정 | 호가창·포지션·리스크 |
| `strategies/*` | 가중치(config)만 변경 | 코드 수정은 디버깅용으로만 |
| `monitor/*` | 고정 | |
| `main.py` | 거의 고정 | `--<contest>` 플래그 한 줄 추가만 |
| `config.yaml` | **자주 변경 (hot reload)** | 가중치·limit·fair price |

## 4. 코딩 스타일

- **Python 3.11+**, 모든 함수/메서드에 **type hint 필수**.
- **Docstring은 한국어**, **변수·함수·클래스명은 영어**.
- **WHY: 주석**: 의사결정이 비자명한 곳에 의도를 남긴다. WHAT은 코드가 말하므로 쓰지 않는다.
  - 좋은 예: `# WHY: rate limit 50/sec 초과 시 거래소가 1초간 ban → 안전 마진 두고 45.`
  - 나쁜 예: `# 카운터를 증가시킴`
- **한 파일 300줄 이하**. 4명이 동시에 만지므로 머지 충돌 최소화.
- **의존성 최소**: `rich`, `pyyaml`, `pytest`, `pytest-asyncio` 정도. 화려한 라이브러리 금지.
- **이벤트 기반(asyncio)**: 폴링 금지. ExchangeAdapter가 콜백으로 Strategy에 push.
- **인터페이스 분리**: Strategy 코드는 `ExchangeAdapter` 추상 클래스만 안다. 구현체를 import하지 않는다.

## 5. 핵심 설계 원칙

1. **Adapter 격리**: 통신 부분과 비즈니스 로직 분리. 당일 Adapter 1개만 새로 짜면 전 시스템 동작.
2. **Intent 기반 Ensemble**: 전략은 주문을 직접 발행하지 않는다. "이 자산을 이 가격에 이만큼 사고 싶다"는 `Intent`만 반환. Ensemble이 모아서 가중평균 → risk_guard 통과 → 최종 주문.
3. **Config hot reload**: `config.yaml` 변경 감지하여 가중치·limit 즉시 반영. 코드 재시작 금지.
4. **안전장치 4종 필수**:
   - Position limit (자산별 절대값)
   - Order rate limit (초당 최대 주문 수)
   - Kill switch (한 호출로 전체 정지 + 미체결 취소 + position 시장가 청산)
   - 전 메시지 timestamp 로깅 (당일 디버깅용 골든 소스)
5. **Mock은 진짜처럼**: Bond fair price 주변 정규분포 호가 + 가짜 다른 팀의 noise. 우리 봇이 실제로 체결되고 양의 PnL을 만들어야 한다.

## 6. 빌드/실행

```bash
# 의존성 설치
pip install -r requirements.txt

# Mock 거래소로 로컬 테스트
python src/main.py --mock

# 당일 실전 (예시)
python src/main.py --tcp --host <exchange-host> --port <port>

# 테스트
python -m pytest tests/ -v
```

## 7. 작업 분담 (대회 당일, 3인)

| 담당 | 영역 | 파일 |
|------|---|---|
| A (Adapter) | 명세서 → 새 어댑터 작성 | `exchange/<contest>_adapter.py` 신규, `main.py`의 `build_adapter` 분기 |
| B (Strategy) | 전략 추가·튜닝, 가중치 조정 | `strategies/*.py`, `config.yaml`의 `strategies`/`assets` |
| C (Risk/Ops) | limit·rate·kill switch + 대시보드·로그 분석 | `core/risk_guard.py`, `monitor/*`, `config.yaml`의 `risk`, 로그 파일 |
