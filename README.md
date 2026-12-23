# strategy_engine

미국 지수 레버리지(**SOXL · TQQQ**)를 대상으로 **ATR14 LOC 주문 계획 알림**과 **시장 약세 조기경보**를 돌리는 저장소입니다.

> 봇은 **주문을 넣지 않습니다** — 알림·가격만 제공하고 실제 체결은 사용자 수동 매매입니다.

---

## 📋 목차

- [개요](#-개요)
- [ATR14 LOC 도구](#-atr14-loc-도구)
- [LOC 주문 규칙 (LS증권)](#-loc-주문-규칙-ls증권)
- [약세 조기경보](#-약세-조기경보)
- [파일 구성](#-파일-구성)
- [설치 및 실행](#-설치-및-실행)
- [GitHub Actions 자동화](#-github-actions-자동화)
- [참고 사항](#-참고-사항)
- [AI 에이전트 영어 공부법](#-ai-에이전트-영어-공부법-english_study)

---

## 📌 개요

1. **ATR14 LOC 알림기** (`atr_loc_notifier.py`) — 매일 미국 장 마감 후 SOXL·TQQQ의 **Wilder ATR14** 기준
   LOC 매수·매도 주문 계획을 **Discord** 로 알림
2. **약세 조기경보** (`bear_market_signals.py`) — 7개 지표를 점수화해 **시장 국면(강세/약세)** 을 Discord 로 알림

---

## 🎯 ATR14 LOC 도구

### 주문 계산 규칙 (단일 소스: `atr_core_rules.compute_order_levels()`)

| 항목 | 계산 |
|------|------|
| 균형가 `E` | `기준선 B ÷ 보유수량 N` |
| 목표거래 `T` | `B × (ATR ÷ 종가) × multiplier_m` |
| 현금건강도 `H` | `min(1, 운영현금 C ÷ B)` |
| 매수비율 `BM` | `min(1, H ÷ 35%)` |
| 밴드 배율 | `symmetric` 이면 `h=1` / `asymmetric_clamped` 이면 `h_buy = clamp(1 ÷ H, low, high)`, `h_sell = clamp(H, low, high)` |
| 매수 LOC 지정가 | `E − buy_atr_mult × h_buy × ATR` (0 이하면 매수 없음) |
| 매도 LOC 지정가 | `E + sell_atr_mult × h_sell × ATR` |
| 예상수입 | `매도대금 × 50% × H` (H < 50% 이면 0) |
| 인출 신호 | `보유수량 × 종가 ≥ 유효 기준선 B × milestone_multiple` **OR** 고점 되돌림(종가 ≤ 최근 N일 최고 종가 × (1 − d)로 처음 내려온 날) |

- ATR은 `attach_wilder_atr()`의 **Wilder ATR14**를 씁니다.
- 종목 설정은 `portfolio_state.json`에 있습니다 (`baseline` · `shares` · `operating_cash` ·
  `buy_atr_mult` · `sell_atr_mult` · `multiplier_m` · `execution_mode` · `atr_period` ·
  `use_constant_baseline` · `keep_min_one_share` · `band_mode` · `band_clamp_low` ·
  `band_clamp_high` · `milestone_multiple` · `high_withdraw_drawdown_pct`(기본 0 = 고점 되돌림 신호 꺼짐) · `high_lookback_days`(기본 252)).
- 알림 메시지에 적용 밴드와 배율(`h_buy`/`h_sell`)을 표시합니다. Discord 2000자 제한을 넘으면 메시지를 나눠 보냅니다.

### 데이터 기준일과 경고

- 기준 거래일은 `expected_latest_trading_date()`가 **NYSE 달력(`pandas_market_calendars`)** 으로 정합니다.
  주말과 미국 휴장일은 건너뛰고 직전 거래일을 씁니다(ET 16:00 이전이면 그 전 거래일).
- 야후 일봉에서 기대 거래일 봉의 `Close`가 비어 있으면, `history_metadata`의 시세 날짜
  (`regularMarketTime`)가 기대 거래일과 같고 `previousClose`가 직전 확정 봉 종가와 이어질 때
  `fast_info`의 `open`/`dayHigh`/`dayLow`/종가로 그 봉을 복원해 **ATR까지 계산합니다** (경고 없음).
- 복원하지 못하면 직전 확정 봉으로 ATR을 계산하고 `regularMarketPrice`를 **보조 시세**로 써서
  기대 거래일의 종가로 표시합니다. 메타데이터를 못 얻으면 `fast_info`로 폴백합니다.
  - 경고: `일봉 확정일(확정일) 기준 — 기대일 일봉 미확정, 보조 시세 반영됨 (ATR14는 확정일 기준)`
  - 보조 시세를 못 받으면 `일봉 확정일(확정일) 기준 — 기대일 일봉 지연, 보조 시세 없음`으로 표시합니다.
- 직전 확정 봉의 Close는 덮어쓰지 않습니다. 일봉 다운로드 함수는 `atr_core_rules.download_daily_raw()`
  하나만 씁니다.

### 백테스트

```bash
python3 atr_core_backtest.py              # 전체: 스윕 · M 비교 · 레짐 롤링 · 밴드 검증
python3 atr_core_backtest.py --only band  # 대칭 vs 비대칭 밴드 검증만
python3 atr_core_backtest.py --only sweep # 승수 조합 스윕만 (m / regime / withdraw 선택 가능)
python3 health_threshold_backtest.py      # 현금건강도 임계치 6년 검증
```

- 체결 판정은 LOC 규칙과 같습니다 — **종가 ≤ 매수 지정가 / 종가 ≥ 매도 지정가일 때 종가로 체결**.
- 모든 백테스트가 실전 `compute_order_levels()` 규칙(수입·최소 1주 유지·고정 기준선 B)을 씁니다.
- 생성 파일: `atr_mult_sweep_comparison.csv` · `atr_multiplier_m_comparison.csv` ·
  `atr_regime_rolling_comparison.csv` · `atr_band_comparison.csv` · `atr_withdraw_comparison.csv`.
- `--only withdraw` 는 인출 신호 비교입니다(신호 없음 / 마일스톤만 / 고점 되돌림만 / OR, d=3·5·10%).
- 승수 스윕은 `vectorbt`를 씁니다(현재 `requirements.txt` 고정 목록에는 없음).

---

## 🔻 LOC 주문 규칙 (LS증권)

1. **LOC(장마감 지정가) 유형으로 주문** — 마감가가 지정가 이하일 때 **종가로 체결**됩니다.
   ⚠️ 일반 지정가로 걸면 장중 터치로 체결돼 판정(종가 기준)과 어긋납니다.
2. 주문 가격은 알림의 `매수 LOC` / `매도 LOC` 가격입니다. 매일 다시 계산되므로 **새 알림의 가격으로 재주문**합니다.
3. 미체결 LOC 주문은 당일 소멸합니다.
4. **체결 추적은 봇이 하지 않습니다** — 증권앱 확인 + 사용자 기록이 기준입니다.

---

## 🌊 약세 조기경보

`bear_market_signals.py` — 7개 지표를 **선행 그룹(고점 경고 0~6점)** 과 **확인 그룹(하락 진행 0~8점)** 으로
나눠 점수화하고, 시장 국면(강세/약세)을 Discord 로 알립니다.

- 선행 = 금리 커브 · Fed 정책 사이클 · 밸류에이션(CAPE) / 확인 = Breadth · 신용 스프레드 · 경제활동(USPHCI YoY) · Sahm · 모멘텀
- 데이터 = FRED CSV · yfinance · multpl.com(CAPE, 3단계 폴백 + 차단 판정)
- 산출물 = `signal_report.json` (리스크 점수 · `data_ok` · `degraded_signals`) · CAPE 캐시 = `cape_cache.json`(둘 다 커밋 대상)
- 결측은 점수 0('정상')과 구분해 **판정 불가**로 표시합니다 (`data_ok=False`)

> 📌 **국면 판정 규칙의 단일 출처는 `bear_market_signals.assess_regime()` 의 docstring** 입니다 — 여기나 다른 문서에 중복 서술하지 마세요.

---

## 📁 파일 구성

| 파일 | 설명 |
|------|------|
| **atr_loc_notifier.py** | 📌 ATR14 LOC 알림 — 장 마감 후 Discord 발송 (GHA 자동화) |
| **atr_core_rules.py** | 공용 규칙: 설정 로드 · yfinance 다운로드 · Wilder ATR · 주문 계산 |
| **portfolio_state.json** | 종목별 기준선 · 보유수량 · 운영현금 · ATR 배수 설정 |
| **atr_core_backtest.py** | 승수 조합 백테스트 스윕 |
| **health_threshold_backtest.py** | 현금건강도 임계치 백테스트 |
| **atr_mult_sweep_comparison.csv** | 승수 스윕 결과 (자동 생성) |
| **bear_market_signals.py** | 약세장 신호 분석 시스템 |
| **signal_report.json** / **cape_cache.json** | 약세 신호 산출물 · CAPE 폴백 캐시 (자동 생성·커밋) |
| **requirements.txt** | Python 의존성 (버전 고정) |
| **pyrightconfig.json** | 타입 검사 설정 (VS Code Pylance) |
| **AGENTS.md** | AI 에이전트 공통 지침 (아키텍처·제거 이력) |
| **english_study/** | 🧑‍🎓 AI 에이전트 영어 공부법 (자세한 매뉴얼은 `english_study/README.md`) |
| **scrapling-project/** | Scrapling 웹 스크래핑 예시 (자체 README·별도 venv) |

### 제거된 파일 (재도입 금지 — 상세는 [AGENTS.md](AGENTS.md))

| 파일 | 제거 이유 |
|------|-----------|
| ~~2σ LOC 도구 (soxl_tqqq_2sigma_alert.py · soxl_tqqq_2sigma_count.py · soxl_tqqq_config.json · soxl_tqqq_2sigma_alert.yml 등)~~ | 2026-12-12 삭제 |
| ~~LOC_DCA_strategy.py · LOC_DCA_strategy_flowchart.py · portfolio_config.json · STRATEGY_RULES.md · test_price_basis.py · loc_dca_strategy.yml · sigma_history.csv~~ | LOC DCA 엔진 삭제 (2026-10-11) |
| ~~swing_alerter.py · swing_config.json · swing_dashboard.html · swing_split_backtest.py · NAMU_SWING_SETUP.md 등~~ | 스윙 투자 알리미 삭제 (2026-10-05 — cron-job.org `swing-monitor` 잡은 콘솔에서 수동 삭제) |
| ~~dollar_alerter.py · dollar_config.json · dollar_dashboard.html · dollar_split_backtest.py~~ | 달러 알리미 삭제 (2026-08-31 — `dollar-monitor` 잡 수동 삭제) |
| ~~MarketStageSystem.py · market_state.json · market_stage_tracker.yml~~ | 판정 결과가 트리거로 미사용 (2026-09-29) |
| ~~fvg_signal_bot.py · fvg_bot_backtest.py · fvg_bot_eval.py · fvg_signal.yml 등~~ | FVG 봇 삭제 (2026-08-08 — cron-job.org 잡 수동 삭제) |
| ~~openprice_trading.py · openprice_bot.yml~~ | 시가봉 박스 단타 삭제 (2026-08-06) |
| ~~DUAL_MODE_SUMMARY.md · TRIGGER_OPTIMIZATION_SUMMARY.md · REALTIME_ALERT_SETUP.md~~ | 듀얼 모드/ATH_DCA 삭제 (2026-08-16) |

---

## 🔧 설치 및 실행

```bash
# 의존성
pip install -r requirements.txt

# ATR14 알림 미리보기 (Discord 발송 없음)
python3 atr_loc_notifier.py --dry-run

# ATR14 알림 실제 발송 (DISCORD_WEBHOOK 필요)
DISCORD_WEBHOOK="https://discord.com/api/webhooks/..." python3 atr_loc_notifier.py

# 다른 상태 파일 사용
python3 atr_loc_notifier.py --state-file portfolio_state.json --dry-run

# 약세 조기경보 (Discord 전송 — DISCORD_WEBHOOK 필요)
python3 bear_market_signals.py
```

---

## 🤖 GitHub Actions 자동화

| 워크플로우 | 트리거 | 설명 |
|------------|--------|------|
| `atr_loc_notifier.yml` | 평일 00:00 UTC (09:00 KST) | SOXL·TQQQ ATR14 LOC 주문 계획 Discord 알림 |
| `bear_market_signals.yml` | 평일 22:00 UTC (07:00 KST) | 시장 국면 리포트 + CAPE 캐시 커밋 |
| `scrapling_docker.yml` | 수동 | Scrapling 브라우저 fetcher 이미지 빌드 |

### 환경 변수 (GitHub Secrets)

| 변수 | 설명 |
|------|------|
| `DISCORD_WEBHOOK` | Discord Webhook 주소 |
| `DISCORD_USER_ID` | Discord 사용자 ID (멘션용) |

---

## 📝 참고 사항

- **시간 기준**: 거래일·시장 판정은 `America/New_York`, 알림 스케줄은 UTC (22:00 UTC = 07:00 KST)
- **가격 기준**: yfinance 종가(15분 지연) — 판정은 모두 **종가 기준**(LOC 체결 규칙과 동일)
- **캐시**: `cape_cache.json` 은 7일 초과 시 `data_ok=False` (낡은 값 조용히 사용 금지)

---

## 🧑‍🎓 AI 에이전트 영어 공부법 (english_study)

유튜브의 챗봇 기반 영어 공부법과 달리, **코딩 에이전트**(대화 + 코드 실행)를 활용한
여행 회화 공부 시스템입니다. 역할극은 에이전트와 채팅으로, 반복 학습은 스크립트가 담당합니다.

- **덱**: `english_study/phrases.json` — 공항/호텔/식당/카페/교통/길 찾기/쇼핑/응급/스몰토크 9개 상황 58개 표현
- **루틴 순서**: `learn`(표현 학습) → 역할극(활용) → `quiz`(확인) → `review`(간격 반복)
- **학습**: `python3 study.py learn [상황]` — 역할극 전에 상황별 표현을 영어+뜻+팁으로 먼저 읽기
- **복습**: `python3 study.py review` — Leitner 간격 반복 (1→3→7→14→30일, 틀리면 리셋)
- **퀴즈**: `python3 study.py quiz [상황]` — 한국어 → 영어 드릴, 틀린 카드는 복습 큐에 자동 등록
- **진척**: `progress.json` (개인 데이터 — gitignore 대상, 자동 생성)

상세 매뉴얼(하루 루틴 · 역할극 규칙 · 프롬프트 모음): [english_study/README.md](english_study/README.md)

---

## 📄 라이선스

본 프로젝트는 독점 소프트웨어입니다. 모든 권리 보유.
