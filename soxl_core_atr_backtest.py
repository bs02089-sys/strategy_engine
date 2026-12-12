"""SOXL 코어 포지션(ATR) 통합 백테스트.

한 파일로 아래를 모두 본다 (주문 계산 규칙은 soxl_core_rules.py 를 실전과 공유):
  [0] 구성 비교: ATR 기간 × 체결 방식(지정가/LOC) × 기준선 방식 5종, 전체 구간·JSON 승수
      + 가중균등 점수(100점) 와 최고 최종자산 표시
  [1] 워크 포워드(Out-of-Sample) 검증 — ATR 기간별
  [2] 시작 시점 민감도 — ATR 기간별
  [3] 승수 격자 — 선택한 승수가 안정적인 구간인지(고원) 튀는 값인지(봉우리) 확인

기준선(B) 방식:
  constant      고정 B (baseline_target 유지)
  card          카드식: 매수마다 B += 매수금액 × 10%
  every_buy     매수마다 B × (1 + b_raise_pct)          ※ 카드식보다 훨씬 공격적으로 B 가 커진다
  streak_3_buy  3연속 매수마다 B × (1 + b_raise_pct)
  hybrid_3buy   고정 B 로 시작 + 3연속 매수 상향(건강도·횟수 제한, 매도 시 복귀 옵션)

사용 예:
    python soxl_atr_backtest.py --period 6y --atr-periods 20,14
    python soxl_atr_backtest.py --period 6y --fill-mode loc --baseline-mode hybrid_3buy   # [1][2] 설정

--period 는 임시로 JSON 의 lookback_period 를 덮어쓴다 (JSON 은 건드리지 않는다).
[0] 은 항상 모든 체결·기준선 조합을 비교하므로 --fill-mode / --baseline-mode 의 영향을 받지 않는다.
"""

import argparse
import math
from dataclasses import dataclass
from typing import Any

import pandas as pd

from soxl_core_rules import (
    BASELINE_GROWTH,
    FILL_LABELS,
    attach_wilder_atr,
    compute_health,
    compute_order_levels,
    fetch_ohlc,
    income_for_sale,
    load_state_and_config,
)

# 현금 고갈 방지를 위한 최소 현금건강도 기준 (%)
MIN_HEALTH_PCT = 15.0

# 가중균등 점수 배점 (4개 항목 각 25점씩 총 100점)
WEIGHT_MDD_DEFENSE = 25.0
WEIGHT_FINAL_ASSET = 25.0
WEIGHT_CASH_HEALTH = 25.0
WEIGHT_MIN_CASH = 25.0

# 격자 끝값에서 최적이 나오면 격자 밖에 더 좋은 값이 있을 수 있어 한 칸씩 넓혀 두었다
BUY_MULTS = [1.5, 2.0, 2.5, 3.0, 3.5, 4.0]
SELL_MULTS = [0.50, 0.75, 1.00, 1.25, 1.50, 2.00]

# 워크 포워드 롤링 윈도우 설정 (거래일 기준)
WF_TRAIN_DAYS = 252
WF_TEST_DAYS = 126
WF_STEP_DAYS = 63
WF_MIN_FOLDS = 4

# 시작 시점 민감도 분석용 주요 기준일 (데이터 범위에 맞춰 자동 필터링)
SENSITIVITY_START_DATES = [
    "2021-12-27",  # 고점 부근 진입
    "2022-10-14",  # 저점 부근 진입
    "2024-01-03",  # 연초 진입
    "2024-07-10",  # 2024년 하반기 조정 직전 진입
    "2024-12-30",  # 최근 2년 구간 시작점
    "2025-04-07",  # 2025년 변동성 구간 진입
]

BASELINE_MODES = {
    "constant": "고정B",
    "card": "카드식(+매수금액×10%)",
    "every_buy": "매수마다 B×1.1",
    "streak_3_buy": "3연속매수 B×1.1",
    "hybrid_3buy": "하이브리드",
}


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


# ─────────────────────────────────────────────
# 기준선(B) 갱신
# ─────────────────────────────────────────────

@dataclass
class BaselineState:
    b: float
    consecutive_buys: int = 0
    raises: int = 0


def apply_baseline_update(
    mode: str,
    st: BaselineState,
    cash: float,
    base_target: float,
    buy_cost: float,
    event: str,
    cfg: dict,
) -> None:
    """체결 직후 기준선 B 를 모드 규칙대로 갱신한다 (st 를 직접 수정).

    hybrid 전용 옵션(최소 건강도·최대 횟수·상향 유지 여부)은 hybrid_3buy 에만 적용한다.
    (예전 코드는 최대 횟수 제한이 streak_3_buy 에도 걸려 순수 3연속 방식이 아니었다)
    """
    raise_pct = float(cfg["b_raise_pct"])

    if event == "buy":
        st.consecutive_buys += 1
        if mode == "card":
            st.b += buy_cost * BASELINE_GROWTH
        elif mode == "every_buy":
            st.b = round(st.b * (1.0 + raise_pct), 2)
            st.raises += 1
            st.consecutive_buys = 0
        elif mode in ("streak_3_buy", "hybrid_3buy") and st.consecutive_buys >= 3:
            allowed = True
            if mode == "hybrid_3buy":
                max_raises = int(cfg["hybrid_max_raises"])
                by_count = max_raises <= 0 or st.raises < max_raises
                by_health = compute_health(cash, st.b) >= float(cfg["hybrid_min_health"])
                allowed = by_count and by_health
            if allowed:
                st.b = round(st.b * (1.0 + raise_pct), 2)
                st.raises += 1
            st.consecutive_buys = 0
    else:  # sell
        st.consecutive_buys = 0
        if mode == "hybrid_3buy" and not bool(cfg["hybrid_keep_raised_b"]):
            st.b = round(base_target, 2)


# ─────────────────────────────────────────────
# 시뮬레이션
# ─────────────────────────────────────────────

def initial_position(first_close: float, state: dict, cfg: dict) -> tuple[float, float, float]:
    """윈도우 시작 시점의 (B, N, C).

    day_one: 카드 'Day one' 규칙 — 첫날 종가로 B 만큼 주식을 사고, 같은 금액을 현금(운영현금)으로 둔다.
    json   : 상태 파일의 보유수량·현금을 그대로 쓴다. 단, 윈도우 시작 가격이 E(=B÷N)와 동떨어져 있으면
             첫 며칠은 '시작 상태 불일치를 메우는 매매'가 결과를 지배한다.
    """
    mode = cfg["baseline_mode"]
    base_target = float(cfg["baseline_target"])
    if mode in ("constant", "hybrid_3buy") and base_target > 0:
        b = base_target
    else:
        b = float(state["baseline_b"])
    if cfg.get("init_mode", "day_one") == "day_one":
        return b, float(math.floor(b / first_close)), b
    return b, float(state["shares_n"]), float(state["operating_cash_c"])


def balanced_score(mdd_pct: float, asset_ratio: float, final_health: float, min_cash_ratio: float) -> float:
    """가중균등 점수(100점): MDD 방어 + 최종자산 + 현금건강도 + 최저현금 (각 25점).

    ※ 현금 관련 항목이 둘(50%)이라 현금을 많이 남기는 구성(적게 사는 구성)이 유리하게 나온다.
    """
    dd_pts = (1.0 - _clamp(abs(mdd_pct) / 100.0, 0.0, 1.0)) * WEIGHT_MDD_DEFENSE
    asset_pts = _clamp((asset_ratio - 0.5) / 1.5, 0.0, 1.0) * WEIGHT_FINAL_ASSET
    health_pts = _clamp(final_health, 0.0, 1.0) * WEIGHT_CASH_HEALTH
    cash_pts = _clamp(min_cash_ratio, 0.0, 1.0) * WEIGHT_MIN_CASH
    return round(_clamp(dd_pts + asset_pts + health_pts + cash_pts, 0.0, 100.0), 2)


def simulate_pair_orders(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    buy_mult: float,
    sell_mult: float,
) -> dict[str, Any]:
    mode = cfg["baseline_mode"]
    fill_mode = cfg.get("fill_mode", "limit")
    base_target = float(cfg["baseline_target"])
    # 고정 기준선은 규칙 모듈의 use_constant_baseline 으로, 나머지 모드는 현재 B 를 그대로 쓴다
    cfg_pair = {
        **cfg,
        "buy_atr_mult": buy_mult,
        "sell_atr_mult": sell_mult,
        "use_constant_baseline": mode == "constant",
    }

    opens = df["Open"].to_numpy(dtype=float)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    atrs = df["ATR"].to_numpy(dtype=float)

    b0, n, c = initial_position(closes[0], state, cfg)
    st = BaselineState(b=b0)
    init_cash = c
    init_total_capital = max(1.0, c + n * closes[0])

    buy_fills = 0
    sell_fills = 0
    income_total = 0.0          # 사용자에게 인출되는 수입 — 계좌 밖으로 나가도 '번 돈'이므로 성과에 포함한다
    min_h_pct = compute_health(c, st.b) * 100.0
    min_cash = c
    equity = [init_total_capital]

    for i in range(1, len(closes)):
        prev_close, prev_atr = closes[i - 1], atrs[i - 1]
        o, h, l, cl = opens[i], highs[i], lows[i], closes[i]

        if n > 0 and st.b > 0 and prev_close > 0 and prev_atr > 0:
            plan = compute_order_levels(st.b, n, c, prev_close, prev_atr, cfg_pair)
            buy_limit, sell_limit = plan["buy_limit"], plan["sell_limit"]
            buy_qty, sell_qty = plan["buy_qty"], plan["sell_qty"]

            # --- 체결 판정 ---
            if fill_mode == "loc":
                # LOC: 종가가 지정가 조건을 만족하면 '종가'로 체결 (매수 ≤ 지정가, 매도 ≥ 지정가)
                buy_hit = buy_qty > 0 and cl <= buy_limit
                sell_hit = sell_qty > 0 and cl >= sell_limit
                buy_px = sell_px = cl
                sides = ["buy"] if buy_hit else (["sell"] if sell_hit else [])
            else:
                # 일반 지정가: 장중 터치 시 체결. 갭으로 지정가를 넘어 시작하면 시가로 체결(카드 규칙).
                buy_hit = buy_qty > 0 and l <= buy_limit
                sell_hit = sell_qty > 0 and h >= sell_limit
                buy_px = min(o, buy_limit) if buy_limit > 0 else 0.0
                sell_px = max(o, sell_limit)
                sides = []
                if buy_hit and sell_hit:
                    # 같은 날 둘 다 체결 가능 (카드 12항: 체결 순서대로 두 건 기록). 일봉만으로는 순서를 알 수
                    # 없어 통상 가정을 쓴다 — 양봉이면 저가→고가(매수 먼저), 음봉이면 고가→저가(매도 먼저).
                    sides = ["buy", "sell"] if cl >= o else ["sell", "buy"]
                elif buy_hit:
                    sides = ["buy"]
                elif sell_hit:
                    sides = ["sell"]

            for side in sides:
                if side == "buy":
                    cost = buy_qty * buy_px
                    c -= cost
                    n += buy_qty
                    buy_fills += 1
                    apply_baseline_update(mode, st, c, base_target, cost, "buy", cfg)
                else:
                    qty = min(sell_qty, int(n))
                    if qty <= 0:
                        continue
                    proceeds = qty * sell_px
                    income = income_for_sale(proceeds, compute_health(c, st.b))
                    c += proceeds - income
                    n -= qty
                    income_total += income
                    sell_fills += 1
                    apply_baseline_update(mode, st, c, base_target, 0.0, "sell", cfg)

        min_h_pct = min(min_h_pct, compute_health(c, st.b) * 100.0)
        min_cash = min(min_cash, c)
        equity.append(c + n * cl + income_total)

    eq = pd.Series(equity, index=df.index)
    rets = eq.pct_change().dropna()
    sharpe = (
        float((rets.mean() / rets.std()) * math.sqrt(252.0))
        if len(rets) > 1 and float(rets.std()) > 0
        else 0.0
    )
    total_asset = float(eq.iloc[-1])
    tot_ret_pct = ((total_asset / float(eq.iloc[0])) - 1.0) * 100.0
    drawdown = (eq - eq.cummax()) / eq.cummax()
    mdd_pct = float(drawdown.min()) * 100.0 if len(drawdown) > 0 else 0.0
    final_health = compute_health(c, st.b)

    score = balanced_score(
        mdd_pct=mdd_pct,
        asset_ratio=total_asset / init_total_capital,
        final_health=final_health,
        min_cash_ratio=min_cash / max(1.0, init_cash),
    )

    return {
        "score": score,
        "sharpe": round(sharpe, 2),
        "total_return_pct": round(tot_ret_pct, 2),
        "total_asset": round(total_asset, 2),     # 현금 + 주식 + 누적 수입
        "mdd_pct": round(mdd_pct, 2),
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "b_raises": st.raises,
        "final_b": round(st.b, 2),
        "min_h_pct": round(float(min_h_pct), 1),
        "final_h_pct": round(float(final_health * 100.0), 1),
        "min_cash": round(float(min_cash), 2),
        "final_c": round(float(c), 2),
        "income_total": round(float(income_total), 2),
    }


# ─────────────────────────────────────────────
# [0] 구성 비교
# ─────────────────────────────────────────────

def run_config_matrix(
    frames: dict[int, pd.DataFrame],
    state: dict,
    cfg: dict,
    buy_mult: float,
    sell_mult: float,
) -> pd.DataFrame:
    rows: list[dict] = []
    for atr_p, df in frames.items():
        for fill_mode in ("limit", "loc"):
            for mode_key, mode_label in BASELINE_MODES.items():
                c2 = {**cfg, "fill_mode": fill_mode, "baseline_mode": mode_key}
                r = simulate_pair_orders(df, state, c2, buy_mult, sell_mult)
                rows.append({
                    "ATR": atr_p,
                    "체결": FILL_LABELS[fill_mode],
                    "기준선": mode_label,
                    "점수": r["score"],
                    "총자산($)": r["total_asset"],
                    "수익률(%)": r["total_return_pct"],
                    "MDD(%)": r["mdd_pct"],
                    "최저현금($)": r["min_cash"],
                    "최종H(%)": r["final_h_pct"],
                    "수입($)": r["income_total"],
                    "B상향": r["b_raises"],
                    "최종B($)": r["final_b"],
                    "매수/매도": f"{r['buy_fills']}/{r['sell_fills']}",
                })
    out = pd.DataFrame(rows)
    if not out.empty:
        best_score = out["점수"].max()
        best_asset = out["총자산($)"].max()
        out["표시"] = [
            ("★" if s == best_score else "") + ("◆" if a == best_asset else "")
            for s, a in zip(out["점수"], out["총자산($)"])
        ]
    return out


# ─────────────────────────────────────────────
# [1] 워크 포워드
# ─────────────────────────────────────────────

def select_best_params_in_sample(
    train_df: pd.DataFrame, state: dict, cfg: dict
) -> tuple[float, float, dict[str, Any]]:
    best_tuple = None
    for buy_m in BUY_MULTS:
        for sell_m in SELL_MULTS:
            metrics = simulate_pair_orders(train_df, state, cfg, buy_m, sell_m)
            cash_ok = metrics["final_h_pct"] >= MIN_HEALTH_PCT
            score_key = (
                cash_ok,
                metrics["sharpe"],
                metrics["total_return_pct"],
                metrics["min_h_pct"],
            )
            if best_tuple is None or score_key > best_tuple[0]:
                best_tuple = (score_key, buy_m, sell_m, metrics)
    assert best_tuple is not None
    return best_tuple[1], best_tuple[2], best_tuple[3]


def run_walk_forward(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    train_days: int = WF_TRAIN_DAYS,
    test_days: int = WF_TEST_DAYS,
    step_days: int = WF_STEP_DAYS,
) -> pd.DataFrame:
    rows: list[dict] = []
    total_len = len(df)
    fold = 1

    start_idx = 0
    while start_idx + train_days + test_days <= total_len:
        train_slice = df.iloc[start_idx: start_idx + train_days]
        test_slice = df.iloc[start_idx + train_days: start_idx + train_days + test_days]

        best_buy, best_sell, _ = select_best_params_in_sample(train_slice, state, cfg)
        oos = simulate_pair_orders(test_slice, state, cfg, best_buy, best_sell)

        rows.append({
            "Fold": fold,
            "Train": f"{train_slice.index[0].date()}~{train_slice.index[-1].date()}",
            "OOS_Test": f"{test_slice.index[0].date()}~{test_slice.index[-1].date()}",
            "선택승수": f"{best_buy:.1f}/{best_sell:.2f}",
            "OOS수익률(%)": oos["total_return_pct"],
            "OOS샤프": oos["sharpe"],
            "최저H(%)": oos["min_h_pct"],
            "최종H(%)": oos["final_h_pct"],
            "수입($)": oos["income_total"],
        })

        fold += 1
        start_idx += step_days

    return pd.DataFrame(rows)


# ─────────────────────────────────────────────
# [2] 시작 시점 민감도
# ─────────────────────────────────────────────

def run_start_date_sensitivity(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    buy_mult: float,
    sell_mult: float,
) -> pd.DataFrame:
    rows: list[dict] = []
    end_date = df.index[-1].date()

    seen_starts: set = set()
    for raw_date in SENSITIVITY_START_DATES:
        target = pd.Timestamp(raw_date)
        if target < df.index[0]:
            continue   # 데이터 시작 이전 날짜는 제외 (첫 봉으로 몰려 같은 행이 반복되던 문제)
        candidates = df.index[df.index >= target]
        if len(candidates) == 0:
            continue
        actual_start = candidates[0]
        if actual_start in seen_starts:
            continue
        seen_starts.add(actual_start)
        sub_df = df.loc[actual_start:]
        if len(sub_df) < 20:
            continue

        metrics = simulate_pair_orders(sub_df, state, cfg, buy_mult, sell_mult)

        # 같은 초기 자산(주식 + 현금)을 그대로 보유했을 때와 비교해야 공정하다
        # (전액 주식 보유와 비교하면 전략의 현금 비중 때문에 항상 불리/유리하게 보인다)
        first, last = float(sub_df["Close"].iloc[0]), float(sub_df["Close"].iloc[-1])
        _, n0, c0 = initial_position(first, state, cfg)
        hold_ret = ((n0 * last + c0) / (n0 * first + c0) - 1.0) * 100.0 if (n0 * first + c0) > 0 else 0.0

        rows.append({
            "시작일": str(actual_start.date()),
            "종료일": str(end_date),
            "거래일수": len(sub_df),
            "전략수익률(%)": metrics["total_return_pct"],
            "동일자산보유(%)": round(hold_ret, 2),
            "MDD(%)": metrics["mdd_pct"],
            "최저H(%)": metrics["min_h_pct"],
            "최종H(%)": metrics["final_h_pct"],
            "수입($)": metrics["income_total"],
            "매수/매도": f"{metrics['buy_fills']}/{metrics['sell_fills']}",
        })

    return pd.DataFrame(rows)


# ─────────────────────────────────────────────
# [3] 승수 격자 (전체 구간)
# ─────────────────────────────────────────────

def run_multiplier_grid(df: pd.DataFrame, state: dict, cfg: dict) -> dict[str, pd.DataFrame]:
    """매수·매도 ATR 배수 격자를 같은 구간에서 돌려 표로 만든다.

    선택한 승수가 '평평한 고원' 위에 있는지, 이웃 칸보다 유독 튀는 '뾰족한 봉우리'인지 확인하는 용도다.
    봉우리라면 과최적화 가능성이 크다.
    """
    rows = []
    for buy_m in BUY_MULTS:
        for sell_m in SELL_MULTS:
            r = simulate_pair_orders(df, state, cfg, buy_m, sell_m)
            rows.append({"buy": buy_m, "sell": sell_m, **r})
    grid = pd.DataFrame(rows)

    def pivot(col: str) -> pd.DataFrame:
        t = grid.pivot(index="buy", columns="sell", values=col)
        t.index.name = "매수\\매도"
        t.columns.name = None
        return t

    return {
        "총자산($)": pivot("total_asset"),
        "MDD(%)": pivot("mdd_pct"),
        "균등점수": pivot("score"),
    }


# ─────────────────────────────────────────────
# 실행
# ─────────────────────────────────────────────

def build_frames(raw_df: pd.DataFrame, atr_periods: list[int]) -> dict[int, pd.DataFrame]:
    """ATR 기간별 데이터프레임. ATR 기간이 길수록 워밍업이 길어 시작일이 늦으므로
    모든 기간을 같은 시작일로 맞춰야 공정하게 비교된다."""
    frames = {p: attach_wilder_atr(raw_df, p) for p in atr_periods}
    common_start = max(f.index[0] for f in frames.values())
    return {p: f.loc[common_start:] for p, f in frames.items()}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="SOXL ATR 코어 포지션 통합 백테스트")
    p.add_argument("--fill-mode", choices=["limit", "loc"], default=None,
                   help="[1][2] 체결 방식. 생략하면 JSON strategy_config.execution_mode")
    p.add_argument("--baseline-mode", choices=list(BASELINE_MODES), default=None,
                   help="[1][2] 기준선 방식. 생략하면 JSON use_constant_baseline (true=constant, false=card)")
    p.add_argument("--init-mode", choices=["day_one", "json"], default="day_one",
                   help="day_one=윈도우 첫날 카드 규칙으로 시작, json=상태 파일 값으로 시작")
    p.add_argument("--period", default=None, help="yfinance 기간 (예: 6y, max). 생략하면 JSON 값")
    p.add_argument("--atr-periods", default=None, help="쉼표 구분 ATR 기간 (예: 20,14). 생략하면 JSON 값")
    p.add_argument("--buy-mult", type=float, default=None, help="[0][2] 매수 ATR 배수 (생략하면 JSON 값)")
    p.add_argument("--sell-mult", type=float, default=None, help="[0][2] 매도 ATR 배수 (생략하면 JSON 값)")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    state, cfg = load_state_and_config()
    cfg["init_mode"] = args.init_mode
    if args.fill_mode is not None:
        cfg["fill_mode"] = args.fill_mode
    if args.baseline_mode is not None:
        cfg["baseline_mode"] = args.baseline_mode
    if args.period:
        cfg["lookback_period"] = args.period
    atr_periods = (
        [int(x) for x in args.atr_periods.split(",") if x.strip()]
        if args.atr_periods
        else [int(cfg["atr_period"])]
    )

    raw_df = fetch_ohlc(str(cfg["ticker"]), str(cfg["lookback_period"]))
    frames = build_frames(raw_df, atr_periods)
    ref_df = next(iter(frames.values()))

    ref_buy = args.buy_mult if args.buy_mult is not None else float(cfg["buy_atr_mult"])
    ref_sell = args.sell_mult if args.sell_mult is not None else float(cfg["sell_atr_mult"])

    print(
        f"[{cfg['ticker']}] 데이터: {ref_df.index[0].date()} ~ {ref_df.index[-1].date()} "
        f"({len(ref_df)}거래일, {cfg['lookback_period']}) | ATR={atr_periods} | M={cfg['multiplier_m']}"
        f" | 시작 방식: {cfg['init_mode']}"
    )
    print(
        f"[1][2] 설정 → 체결: {FILL_LABELS[cfg['fill_mode']]} | 기준선: {BASELINE_MODES[cfg['baseline_mode']]}"
    )
    print(
        f"하이브리드 설정: 상향유지={cfg['hybrid_keep_raised_b']} | 최소현금건강도={cfg['hybrid_min_health'] * 100:.0f}%"
        f" | 최대상향={cfg['hybrid_max_raises'] or '무제한'} | 상향률={cfg['b_raise_pct'] * 100:.0f}%\n"
    )

    matrix = run_config_matrix(frames, state, cfg, ref_buy, ref_sell)
    print(f"=== [0] 구성 비교 (전체 구간, Buy={ref_buy:.1f} / Sell={ref_sell:.2f}) — 총자산은 현금+주식+누적 수입 ===")
    print(matrix.to_string(index=False))
    print("★ 균등점수 1위 | ◆ 최고 최종자산")
    print(
        f"※ 균등점수(100점) = MDD방어({WEIGHT_MDD_DEFENSE:.0f}) + 최종자산({WEIGHT_FINAL_ASSET:.0f})"
        f" + 현금건강도({WEIGHT_CASH_HEALTH:.0f}) + 최저현금({WEIGHT_MIN_CASH:.0f}) — 현금 항목이 50%라 현금을 많이 남기는 구성이 유리합니다."
    )
    print("※ 한 번의 경로 결과입니다. 시작 시점·데이터 길이에 따라 순위가 바뀔 수 있으니 [1][2] 와 함께 보세요.\n")

    for atr_p, df in frames.items():
        print(f"################ ATR {atr_p} ################")
        wf_df = run_walk_forward(df, state, cfg)
        print("=== [1] 워크 포워드 (Out-of-Sample) 검증 결과 ===")
        if wf_df.empty:
            print("데이터 길이가 워크 포워드 창 크기보다 짧습니다. --period 를 늘리거나 WF_*_DAYS 를 줄이세요.\n")
        else:
            print(wf_df.to_string(index=False))
            print(
                f"OOS 평균 수익률: {wf_df['OOS수익률(%)'].mean():.2f}% | "
                f"OOS 평균 샤프: {wf_df['OOS샤프'].mean():.2f} | "
                f"구간 중 최저 H: {wf_df['최저H(%)'].min():.1f}%"
            )
            if len(wf_df) < WF_MIN_FOLDS:
                print(f"⚠️ 폴드가 {len(wf_df)}개뿐이라 검증력이 약합니다 — --period 6y 이상 권장")
            edge = wf_df["선택승수"].str.split("/", expand=True).astype(float)
            if (edge[0] >= max(BUY_MULTS)).any() or (edge[1] >= max(SELL_MULTS)).any():
                print("⚠️ 일부 폴드의 선택 승수가 격자 끝값입니다 — 더 좋은 값이 격자 밖에 있을 수 있습니다")
            print()

        sens_df = run_start_date_sensitivity(df, state, cfg, ref_buy, ref_sell)
        print(f"=== [2] 시작 시점 민감도 비교 (Buy={ref_buy:.1f} / Sell={ref_sell:.2f}) ===")
        skipped = [d for d in SENSITIVITY_START_DATES if pd.Timestamp(d) < df.index[0]]
        if skipped:
            print(f"※ 데이터 시작({df.index[0].date()}) 이전인 시작일 {len(skipped)}개 제외: {', '.join(skipped)}")
        if sens_df.empty:
            print("비교 가능한 시작 시점 데이터가 없습니다. (--period 를 6y 이상으로 늘려 보세요)\n")
        else:
            print(sens_df.to_string(index=False))
            print()

        grid = run_multiplier_grid(df, state, cfg)
        print(
            f"=== [3] 승수 격자 (전체 구간, 체결: {FILL_LABELS[cfg['fill_mode']]}, 기준선: {BASELINE_MODES[cfg['baseline_mode']]})"
            f" — 현재 JSON 승수 Buy={cfg['buy_atr_mult']:.1f} / Sell={cfg['sell_atr_mult']:.2f} ==="
        )
        for title, table in grid.items():
            print(f"[{title}]")
            print(table.to_string(float_format=lambda v: f"{v:,.2f}"))
            print()
        print("※ 이웃 칸과 비슷한 값이 넓게 이어지면 안정적(고원), 한 칸만 유독 좋으면 과최적화 의심(봉우리)입니다.\n")


if __name__ == "__main__":
    main()