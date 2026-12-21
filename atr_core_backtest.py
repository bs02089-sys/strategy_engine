"""ATR14 LOC 백테스트·검증 통합 스크립트.

1) 승수 조합 스윕                -> atr_mult_sweep_comparison.csv
2) multiplier_m 0.25 vs 0.50 비교 -> atr_multiplier_m_comparison.csv
3) 레짐별 조합 롤링 비교           -> atr_regime_rolling_comparison.csv
4) 대칭 vs 비대칭 밴드 검증        -> atr_band_comparison.csv
5) 인출 신호(마일스톤 vs 고점 되돌림) -> atr_withdraw_comparison.csv

모든 백테스트가 실전 `compute_order_levels()` 규칙(LOC 종가 체결·수입·최소 1주 유지)을 쓴다.
"""

from __future__ import annotations

import argparse
from typing import Any

import numpy as np
import pandas as pd
import vectorbt as vbt
import yfinance as yf

from atr_core_rules import (
    DEFAULT_ATR_PERIOD,
    DEFAULT_BAND_PROFILES,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    income_for_sale,
    load_dotenv,
    rolling_high_series,
)

PERIOD = "2y"
ATR_PERIOD = DEFAULT_ATR_PERIOD
MULTIPLIER_M = 0.50
KEEP_MIN_ONE_SHARE = True

INIT_B = 10000.0
INIT_N = 200
INIT_C = 10000.0

# 종목별 비교 후보 조합 (buy_mult, sell_mult)
TICKER_CANDIDATES: dict[str, list[tuple[float, float]]] = {
    "SOXL": [
        (1.50, 0.50),
        (2.00, 0.50),
        (2.00, 0.75),
        (2.50, 0.50),
        (2.50, 1.00),
        (3.00, 1.50),
    ],
    "TQQQ": [
        (0.75, 1.00),
        (0.75, 1.50),
        (1.00, 1.00),
        (1.00, 1.50),
        (1.25, 1.50),
        (1.50, 1.50),
    ],
}

# multiplier_m 비교
MULTIPLIERS = [0.25, 0.50]

# 레짐 정의: ATR% 를 252일 중앙값으로 나눈 비율(전일 정보까지)로 3단계 구분
VOL_LOOKBACK = 252
VOL_LOW = 0.8
VOL_HIGH = 1.2
REGIME_PERIOD = "10y"
ROLL_WINDOW = 504   # 약 2년
ROLL_STEP = 126     # 약 6개월
REGIME_LABELS = {"low": "저변동(상승)", "mid": "중간(조정)", "high": "고변동(하락)"}
BEST_FIXED_PAIRS: dict[str, tuple[float, float]] = {
    "SOXL": (2.00, 0.50),
    "TQQQ": (1.50, 1.50),
}

# 밴드 검증 구간
BAND_START = "2020-12-16"
BAND_END = "2026-12-16"
BAND_M = 0.25
BAND_MODES = ["symmetric", "asymmetric_clamped"]

# 인출 신호 비교 구간
WITHDRAW_PERIOD = "10y"
WITHDRAW_DD_OPTIONS = [0.03, 0.05, 0.10]


def build_sim_cfg(
    ticker: str,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float = MULTIPLIER_M,
    band_mode: str | None = None,
) -> dict[str, Any]:
    prof = DEFAULT_BAND_PROFILES.get(ticker.upper())
    return {
        "ticker": ticker,
        "lookback_period": PERIOD,
        "atr_period": ATR_PERIOD,
        "buy_atr_mult": float(buy_mult),
        "sell_atr_mult": float(sell_mult),
        "multiplier_m": float(multiplier_m),
        "use_constant_baseline": False,
        "baseline_target": 0.0,
        "keep_min_one_share": KEEP_MIN_ONE_SHARE,
        "fill_mode": "loc",
        "band_mode": band_mode if band_mode is not None else (prof.mode if prof is not None else "symmetric"),
        "band_clamp_low": prof.clamp_low if prof is not None else 0.5,
        "band_clamp_high": prof.clamp_high if prof is not None else 1.8,
        "milestone_multiple": 2.0,
        "high_withdraw_drawdown_pct": 0.0,
        "high_lookback_days": 252,
    }


def _mdd_pct(values: list[float]) -> float:
    """자산 곡선의 최대낙폭(%)."""
    if not values:
        return 0.0
    s = pd.Series(values, dtype=float)
    peak = s.cummax()
    return round(float(((s / peak) - 1.0).min()) * 100.0, 2)


def simulate_orders(
    ticker: str,
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float = MULTIPLIER_M,
    allowed_regimes: set[str] | None = None,
    regime_pairs: dict[str, tuple[float, float]] | None = None,
    band_mode: str | None = None,
    withdraw_mode: str = "none",
    high_drawdown_pct: float = 0.05,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    b = float(INIT_B)
    n = int(INIT_N)
    c = float(INIT_C)
    default_pair = (float(buy_mult), float(sell_mult))
    cfg = build_sim_cfg(ticker, buy_mult, sell_mult, multiplier_m, band_mode)
    if regime_pairs is not None:
        cfg["lookback_period"] = REGIME_PERIOD
    if withdraw_mode in ("high", "both"):
        cfg["high_withdraw_drawdown_pct"] = float(high_drawdown_pct)
    if withdraw_mode not in ("milestone", "both"):
        cfg["milestone_multiple"] = 1e9  # milestone 신호 비활성
    high_lookback = int(cfg.get("high_lookback_days", 252))
    clamp_low = float(cfg["band_clamp_low"])
    clamp_high = float(cfg["band_clamp_high"])
    has_regime = "REGIME" in df.columns

    first_close = float(df["Close"].iloc[0])
    init_total_capital = round(c + (n * first_close), 2)
    close_vals = df["Close"].astype(float).tolist()
    high_vals = rolling_high_series(df["Close"].astype(float), high_lookback).tolist()

    order_sizes = pd.Series(0.0, index=df.index, dtype=float)
    order_prices = pd.Series(float("nan"), index=df.index, dtype=float)

    if n > 0:
        order_sizes.iloc[0] = float(n)
        order_prices.iloc[0] = first_close

    buy_fills = 0
    sell_fills = 0
    withdraw_fills = 0
    withdraw_income = 0.0
    sub_35_days = 0
    zero_health_days = 0
    total_withdrawn = 0.0
    account_curve = [round(c + n * first_close, 2)]
    stock_curve = [round(n * first_close, 2)]
    total_curve = [round(c + n * first_close, 2)]
    buy_clamp_low_days = 0
    buy_clamp_high_days = 0
    sell_clamp_low_days = 0
    sell_clamp_high_days = 0

    for i in range(1, len(df)):
        idx = df.index[i]
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR"].iloc[i - 1])
        day_close = float(df["Close"].iloc[i])

        if prev_close <= 0 or prev_atr <= 0:
            account_curve.append(round(c + n * day_close, 2))
            stock_curve.append(round(n * day_close, 2))
            total_curve.append(round(c + n * day_close + total_withdrawn, 2))
            continue

        reg_raw = df["REGIME"].iloc[i] if has_regime else None
        reg = reg_raw if isinstance(reg_raw, str) else None
        if allowed_regimes is not None and reg not in allowed_regimes:
            account_curve.append(round(c + n * day_close, 2))
            stock_curve.append(round(n * day_close, 2))
            total_curve.append(round(c + n * day_close + total_withdrawn, 2))
            continue
        cur_buy, cur_sell = default_pair
        if regime_pairs is not None and reg in regime_pairs:
            cur_buy, cur_sell = regime_pairs[reg]
        cfg["buy_atr_mult"] = float(cur_buy)
        cfg["sell_atr_mult"] = float(cur_sell)

        plan = compute_order_levels(
            baseline=b,
            shares=n,
            cash=c,
            ref_close=prev_close,
            ref_atr=prev_atr,
            cfg=cfg,
            rolling_high=float(high_vals[i - 1]) if i >= 1 else None,
            prev_rolling_high=float(high_vals[i - 2]) if i >= 2 else None,
            prev_close=float(close_vals[i - 2]) if i >= 2 else None,
        )

        health_val = float(plan["health"])
        if health_val < 0.35:
            sub_35_days += 1
        if health_val <= 0.0:
            zero_health_days += 1
        h_buy = float(plan["band_h_buy"])
        h_sell = float(plan["band_h_sell"])
        if np.isclose(h_buy, clamp_low):
            buy_clamp_low_days += 1
        if np.isclose(h_buy, clamp_high):
            buy_clamp_high_days += 1
        if np.isclose(h_sell, clamp_low):
            sell_clamp_low_days += 1
        if np.isclose(h_sell, clamp_high):
            sell_clamp_high_days += 1

        buy_qty = int(plan["buy_qty"])
        buy_limit = float(plan["buy_limit"])
        sell_qty = int(plan["sell_qty"])
        sell_limit = float(plan["sell_limit"])

        # LOC: 종가가 매수 지정가 이하일 때 종가로 체결
        if buy_qty > 0 and buy_limit > 0 and day_close > 0 and day_close <= buy_limit:
            actual_qty = min(buy_qty, int(c // day_close))
            if actual_qty > 0:
                buy_cost = round(actual_qty * day_close, 2)
                c = round(c - buy_cost, 2)
                n = int(n + actual_qty)
                order_sizes.loc[idx] = float(actual_qty)
                order_prices.loc[idx] = day_close
                buy_fills += 1

        # LOC: 종가가 매도 지정가 이상일 때 종가로 체결
        elif sell_qty > 0 and sell_limit > 0 and day_close >= sell_limit:
            proceeds = round(sell_qty * day_close, 2)
            income = round(float(income_for_sale(proceeds, health_val)), 2)
            retained = max(0.0, round(proceeds - income, 2))
            c = round(c + retained, 2)
            total_withdrawn += income
            n = int(n - sell_qty)
            order_sizes.loc[idx] = float(-sell_qty)
            order_prices.loc[idx] = day_close
            sell_fills += 1

        # 인출 신호(마일스톤 OR 고점 되돌림): 보통 매도 수량만큼 종가에 추가로 팔아 수입만 인출
        # (같은 날 매수 체결이 있으면 건너뛴다)
        if (
            withdraw_mode != "none"
            and bool(plan.get("withdraw_triggered", False))
            and float(order_sizes.loc[idx]) <= 0
        ):
            max_sellable = max(0, n - 1) if KEEP_MIN_ONE_SHARE else n
            w_qty = min(max_sellable, int(plan["sell_qty"]))
            if w_qty > 0 and day_close > 0:
                proceeds = round(w_qty * day_close, 2)
                income = round(float(income_for_sale(proceeds, health_val)), 2)
                retained = max(0.0, round(proceeds - income, 2))
                c = round(c + retained, 2)
                total_withdrawn += income
                withdraw_income += income
                n = int(n - w_qty)
                order_sizes.loc[idx] = float(order_sizes.loc[idx]) - float(w_qty)
                order_prices.loc[idx] = day_close
                withdraw_fills += 1

        account_curve.append(round(c + n * day_close, 2))
        stock_curve.append(round(n * day_close, 2))
        total_curve.append(round(c + n * day_close + total_withdrawn, 2))

    final_h_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0
    return (
        order_sizes,
        order_prices,
        {
            "init_capital": init_total_capital,
            "buy_fills": buy_fills,
            "sell_fills": sell_fills,
            "sub_35_days": sub_35_days,
            "zero_health_days": zero_health_days,
            "final_b": round(b, 2),
            "final_c": round(c, 2),
            "final_n": n,
            "final_h_pct": final_h_pct,
            "buy_clamp_low_days": buy_clamp_low_days,
            "buy_clamp_high_days": buy_clamp_high_days,
            "sell_clamp_low_days": sell_clamp_low_days,
            "sell_clamp_high_days": sell_clamp_high_days,
            "total_withdrawn": round(total_withdrawn, 2),
            "withdraw_fills": withdraw_fills,
            "withdraw_income": round(withdraw_income, 2),
            "total_return_pct": round((total_curve[-1] / init_total_capital - 1.0) * 100.0, 2) if init_total_capital > 0 else 0.0,
            "account_mdd_pct": _mdd_pct(account_curve),
            "stock_mdd_pct": _mdd_pct(stock_curve),
            "total_mdd_pct": _mdd_pct(total_curve),
        },
    )


def _evaluate(
    ticker: str,
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float = MULTIPLIER_M,
    **kwargs: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    sizes, prices, meta = simulate_orders(
        ticker, df, buy_mult, sell_mult, multiplier_m, **kwargs
    )
    close = df["Close"]
    pf = vbt.Portfolio.from_orders(
        close=close,
        size=sizes,
        price=prices.fillna(close),
        init_cash=meta["init_capital"],
        fees=0.0,
        freq="1D",
    )
    metrics = {
        "총수익률(%)": round(float(pf.total_return()) * 100.0, 2),
        "최대낙폭(%)": round(float(pf.max_drawdown()) * 100.0, 2),
        "샤프비율": round(float(pf.sharpe_ratio()), 2),
        "매수체결": meta["buy_fills"],
        "매도체결": meta["sell_fills"],
        "H<35%일수": meta["sub_35_days"],
        "최종건강도(%)": meta["final_h_pct"],
        "최종현금($)": meta["final_c"],
    }
    return metrics, meta


def _compute_composite_score(row: pd.Series) -> float:
    """샤프비율, 총수익률, 낙폭 방어, 최종 현금건강도를 결합한 선정 점수."""
    sharpe_term = float(row["샤프비율"]) * 40.0
    return_term = float(row["총수익률(%)"]) * 0.40
    dd_term = (100.0 - abs(float(row["최대낙폭(%)"]))) * 0.25
    health_term = float(row["최종건강도(%)"]) * 0.20
    low_health_penalty = float(row["H<35%일수"]) * 0.15
    return round(sharpe_term + return_term + dd_term + health_term - low_health_penalty, 2)


def select_top_pick(tbl: pd.DataFrame) -> tuple[int, pd.Series]:
    """종목 비교표에서 복합 점수 기준 1위 행 인덱스와 시리즈를 반환한다."""
    scored = tbl.copy()
    scored["_score"] = scored.apply(_compute_composite_score, axis=1)
    best_idx = int(scored["_score"].idxmax())
    return best_idx, tbl.loc[best_idx]


# ─────────────────────────────────────────────
# 1) 승수 조합 스윕
# ─────────────────────────────────────────────

def run_ticker_sweep(ticker: str, pairs: list[tuple[float, float]]) -> tuple[pd.DataFrame, pd.Series]:
    raw_df = fetch_ohlc(ticker, PERIOD)
    df = attach_wilder_atr(raw_df, ATR_PERIOD)

    rows: list[dict[str, Any]] = []
    for buy_m, sell_m in pairs:
        label = f"Buy={buy_m:.2f} / Sell={sell_m:.2f}"
        metrics, _ = _evaluate(ticker, df, buy_m, sell_m)
        rows.append({"탑픽": "", "종목": ticker, "조합": label, **metrics})

    tbl = pd.DataFrame(rows)
    best_idx, best_row = select_top_pick(tbl)
    tbl.loc[best_idx, "탑픽"] = "★ TOP"
    return tbl, best_row


def run_base_sweep() -> None:
    all_tables: list[pd.DataFrame] = []
    top_picks: list[pd.Series] = []

    for ticker, pairs in TICKER_CANDIDATES.items():
        tbl, best_row = run_ticker_sweep(ticker, pairs)
        all_tables.append(tbl)
        top_picks.append(best_row)
        print(f"\n=== [{ticker}] 승수 조합 비교 ===")
        print(tbl.to_string(index=False))

    print("\n" + "=" * 60)
    print("🏆 종목별 백테스트 탑픽 요약")
    print("=" * 60)
    for pick in top_picks:
        print(
            f"- [{pick['종목']}] {pick['조합']} | "
            f"수익률: {pick['총수익률(%)']}% | MDD: {pick['최대낙폭(%)']}% | "
            f"샤프: {pick['샤프비율']} | 최종건강도: {pick['최종건강도(%)']}% "
            f"(${pick['최종현금($)']:,.2f}) | H<35%: {pick['H<35%일수']}일"
        )

    combined = pd.concat(all_tables, ignore_index=True)
    combined.to_csv("atr_mult_sweep_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n비교 결과가 'atr_mult_sweep_comparison.csv'로 저장되었습니다.")


# ─────────────────────────────────────────────
# 2) multiplier_m 비교
# ─────────────────────────────────────────────

def run_multiplier_sweep(
    ticker: str,
    pairs: list[tuple[float, float]],
    m_vals: list[float],
) -> pd.DataFrame:
    df = attach_wilder_atr(fetch_ohlc(ticker, PERIOD), ATR_PERIOD)
    rows: list[dict[str, Any]] = []

    for m_val in m_vals:
        for buy_m, sell_m in pairs:
            metrics, _ = _evaluate(ticker, df, buy_m, sell_m, m_val)
            rows.append(
                {
                    "종목": ticker,
                    "M": m_val,
                    "조합": f"Buy={buy_m:.2f} / Sell={sell_m:.2f}",
                    **metrics,
                }
            )

    tbl = pd.DataFrame(rows)
    tbl["_score"] = tbl.apply(_compute_composite_score, axis=1)
    return tbl


def run_multiplier_m_comparison() -> None:
    all_tables: list[pd.DataFrame] = []
    for ticker, pairs in TICKER_CANDIDATES.items():
        tbl = run_multiplier_sweep(ticker, pairs, MULTIPLIERS)
        all_tables.append(tbl)
        print(f"\n=== [{ticker}] multiplier_m 0.25 vs 0.50 ===")
        print(tbl.drop(columns=["_score"]).to_string(index=False))
        print("\n--- M 별 최고 점수 조합 ---")
        for m_val in MULTIPLIERS:
            sub = tbl[tbl["M"] == m_val]
            best = sub.sort_values("_score", ascending=False).iloc[0]
            score = float(best["_score"])
            print(
                f"[{ticker}] M={m_val:.2f} → {best['조합']} | "
                f"수익률 {best['총수익률(%)']}% | MDD {best['최대낙폭(%)']}% | "
                f"샤프 {best['샤프비율']} | 건강도 {best['최종건강도(%)']}% | "
                f"점수 {score:.2f}"
            )

    combined = pd.concat(all_tables, ignore_index=True)
    combined.to_csv("atr_multiplier_m_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n비교 결과가 'atr_multiplier_m_comparison.csv'로 저장되었습니다.")


# ─────────────────────────────────────────────
# 3) 레짐별 승수 조합 롤링 비교
# ─────────────────────────────────────────────

def attach_regime(df: pd.DataFrame) -> pd.DataFrame:
    """ATR% / 252일 중앙값 비율(전일까지)로 당일 레짐을 붙인다."""
    df = df.copy()
    atr_pct = df["ATR"] / df["Close"]
    med = atr_pct.rolling(VOL_LOOKBACK, min_periods=60).median()
    ratio = (atr_pct / med).shift(1)

    conditions = [
        (ratio <= VOL_LOW).fillna(False).to_numpy(dtype=bool),
        ((ratio > VOL_LOW) & (ratio < VOL_HIGH)).fillna(False).to_numpy(dtype=bool),
        (ratio >= VOL_HIGH).fillna(False).to_numpy(dtype=bool),
    ]
    choices = ["low", "mid", "high"]
    regime_vals = np.select(conditions, choices, default="")

    df["ATR_RATIO"] = ratio
    df["REGIME"] = pd.Series(
        [val if val else None for val in regime_vals],
        index=df.index,
        dtype="object",
    )
    return df


def _pick_best_pair_by_regime(
    ticker: str,
    df: pd.DataFrame,
    pairs: list[tuple[float, float]],
    multiplier_m: float,
) -> dict[str, tuple[float, float]]:
    """각 레짐에서만 거래했을 때 복합 점수가 가장 높은 조합을 고른다.

    ponytail: 전체 구간(in-sample)에서 고른 낙관적 매핑이다 —
    이 매핑이 롤링 구간에서도 이기지 못하면 레짐별 승수는 도입하지 않는다.
    """
    mapping: dict[str, tuple[float, float]] = {}
    for regime in ("low", "mid", "high"):
        best_pair = pairs[0]
        best_score = float("-inf")
        for buy_m, sell_m in pairs:
            m, _ = _evaluate(
                ticker, df, buy_m, sell_m, multiplier_m,
                allowed_regimes={regime},
            )
            score = _compute_composite_score(pd.Series(m))
            if score > best_score:
                best_score = score
                best_pair = (buy_m, sell_m)
        mapping[regime] = best_pair
        print(
            f"[{ticker}] {REGIME_LABELS[regime]} 최적 조합: "
            f"Buy={best_pair[0]:.2f} / Sell={best_pair[1]:.2f} (점수 {best_score:.2f})"
        )
    return mapping


def run_regime_analysis(
    ticker: str,
    pairs: list[tuple[float, float]],
    multiplier_m: float,
) -> list[dict[str, Any]]:
    raw = fetch_ohlc(ticker, REGIME_PERIOD)
    df = attach_regime(attach_wilder_atr(raw, ATR_PERIOD))
    fixed_pair = BEST_FIXED_PAIRS[ticker]
    mapping = _pick_best_pair_by_regime(ticker, df, pairs, multiplier_m)

    rows: list[dict[str, Any]] = []
    start = 0
    while start + ROLL_WINDOW <= len(df):
        win = df.iloc[start : start + ROLL_WINDOW]
        if win["REGIME"].dropna().empty:
            start += ROLL_STEP
            continue
        b, s = fixed_pair
        fixed_m, _ = _evaluate(ticker, win, b, s, multiplier_m, regime_pairs=None)
        reg_m, _ = _evaluate(ticker, win, b, s, multiplier_m, regime_pairs=mapping)
        rows.append(
            {
                "종목": ticker,
                "구간시작": f"{win.index[0]:%Y-%m-%d}",
                "구간끝": f"{win.index[-1]:%Y-%m-%d}",
                "고정수익(%)": fixed_m["총수익률(%)"],
                "레짐수익(%)": reg_m["총수익률(%)"],
                "고정MDD(%)": fixed_m["최대낙폭(%)"],
                "레짐MDD(%)": reg_m["최대낙폭(%)"],
                "고정샤프": fixed_m["샤프비율"],
                "레짐샤프": reg_m["샤프비율"],
                "레짐우위": reg_m["총수익률(%)"] > fixed_m["총수익률(%)"],
            }
        )
        start += ROLL_STEP

    tbl = pd.DataFrame(rows)
    print(f"\n=== [{ticker}] 레짐별 조합 vs 고정 조합 (롤링 {ROLL_WINDOW}봉) ===")
    print(tbl.to_string(index=False))
    n_win = len(tbl)
    wins = int(tbl["레짐우위"].sum())
    print(
        f"[{ticker}] 레짐 우위 {wins}/{n_win} 구간 | "
        f"평균수익 고정 {tbl['고정수익(%)'].mean():.2f}% vs 레짐 {tbl['레짐수익(%)'].mean():.2f}% | "
        f"평균MDD 고정 {tbl['고정MDD(%)'].mean():.2f}% vs 레짐 {tbl['레짐MDD(%)'].mean():.2f}% | "
        f"평균샤프 고정 {tbl['고정샤프'].mean():.2f} vs 레짐 {tbl['레짐샤프'].mean():.2f}"
    )
    return rows


def run_regime_comparison() -> None:
    print("\n" + "=" * 60)
    print("레짐별 승수 조합 롤링 비교 (M=0.25)")
    print("=" * 60)
    regime_rows: list[dict[str, Any]] = []
    for ticker, pairs in TICKER_CANDIDATES.items():
        regime_rows.extend(run_regime_analysis(ticker, pairs, 0.25))
    pd.DataFrame(regime_rows).to_csv(
        "atr_regime_rolling_comparison.csv", index=False, encoding="utf-8-sig"
    )
    print("\n레짐 비교 결과가 'atr_regime_rolling_comparison.csv'로 저장되었습니다.")


# ─────────────────────────────────────────────
# 4) 대칭 vs 비대칭 밴드 검증
# ─────────────────────────────────────────────

def load_price_df(ticker: str, start: str, end: str) -> pd.DataFrame:
    df = yf.download(
        ticker,
        start=start,
        end=end,
        progress=False,
        auto_adjust=True,
    )
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    return attach_wilder_atr(df, ATR_PERIOD).dropna().copy()


def run_band_verification(tickers: list[str], start: str, end: str) -> None:
    rows: list[dict[str, Any]] = []
    for ticker in tickers:
        df = load_price_df(ticker, start, end)
        if df.empty:
            print(f"\n[{ticker}] 데이터 없음 -> 건너뜀")
            continue
        pair = BEST_FIXED_PAIRS.get(ticker, TICKER_CANDIDATES[ticker][0])
        buy_m, sell_m = pair

        slices = [("FULL", df)]
        if len(df) >= 40:
            mid = len(df) // 2
            slices.extend([("H1", df.iloc[:mid]), ("H2", df.iloc[mid:])])

        ticker_rows: list[dict[str, Any]] = []
        for label, part in slices:
            for mode in BAND_MODES:
                metrics, meta = _evaluate(
                    ticker, part, buy_m, sell_m, BAND_M, band_mode=mode
                )
                ticker_rows.append(
                    {
                        "구간": f"{ticker}:{label}",
                        "모드": mode,
                        "총수익률(%)": metrics["총수익률(%)"],
                        "계좌MDD(%)": meta["account_mdd_pct"],
                        "주식가치MDD(%)": meta["stock_mdd_pct"],
                        "총자산MDD(%)": meta["total_mdd_pct"],
                        "샤프비율": metrics["샤프비율"],
                        "매수/매도": f"{metrics['매수체결']}/{metrics['매도체결']}",
                        "매수클램프(L/H)": f"{meta['buy_clamp_low_days']}/{meta['buy_clamp_high_days']}",
                        "매도클램프(L/H)": f"{meta['sell_clamp_low_days']}/{meta['sell_clamp_high_days']}",
                    }
                )
        rows.extend(ticker_rows)

    if not rows:
        return
    tbl = pd.DataFrame(rows)
    print(
        f"\n=== 대칭 vs 비대칭 밴드 검증 | {start} ~ {end} | "
        f"M={BAND_M} | Wilder ATR14 | H=C/B | LOC 종가 체결 ==="
    )
    print(tbl.to_string(index=False))

    # 같은 구간의 asymmetric_clamped - symmetric 차이 요약
    diffs: list[dict[str, Any]] = []
    for label in tbl["구간"].unique():
        sub = tbl[tbl["구간"] == label]
        sym = sub[sub["모드"] == "symmetric"].iloc[0]
        asym = sub[sub["모드"] == "asymmetric_clamped"].iloc[0]
        diffs.append(
            {
                "구간": label,
                "수익률차(pt)": round(
                    float(asym["총수익률(%)"] - sym["총수익률(%)"]), 2
                ),
                "계좌MDD차(pt)": round(
                    float(asym["계좌MDD(%)"] - sym["계좌MDD(%)"]), 2
                ),
                "주식MDD차(pt)": round(
                    float(asym["주식가치MDD(%)"] - sym["주식가치MDD(%)"]), 2
                ),
                "총자산MDD차(pt)": round(
                    float(asym["총자산MDD(%)"] - sym["총자산MDD(%)"]), 2
                ),
                "샤프차": round(float(asym["샤프비율"] - sym["샤프비율"]), 2),
            }
        )
    print("\n[비대칭(clamped) − 대칭 차이]")
    print(pd.DataFrame(diffs).to_string(index=False))
    tbl.to_csv("atr_band_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n밴드 검증 결과가 'atr_band_comparison.csv'로 저장되었습니다.")


def run_withdraw_comparison(tickers: list[str], period: str = WITHDRAW_PERIOD) -> None:
    """인출 신호 비교: 없음 / 마일스톤만 / 고점 되돌림만 / 마일스톤 OR 고점."""
    rows: list[dict[str, Any]] = []
    for ticker in tickers:
        df = attach_wilder_atr(fetch_ohlc(ticker, period), ATR_PERIOD)
        buy_m, sell_m = BEST_FIXED_PAIRS.get(ticker, TICKER_CANDIDATES[ticker][0])
        configs: list[tuple[str, str, float]] = [
            ("신호 없음", "none", 0.0),
            ("마일스톤만", "milestone", 0.0),
        ]
        for dd in WITHDRAW_DD_OPTIONS:
            configs.append((f"고점되돌림만 d={dd * 100:.0f}%", "high", dd))
            configs.append((f"마일스톤 OR 고점 d={dd * 100:.0f}%", "both", dd))
        for label, mode, dd in configs:
            metrics, meta = _evaluate(
                ticker, df, buy_m, sell_m, BAND_M,
                withdraw_mode=mode, high_drawdown_pct=dd,
            )
            rows.append(
                {
                    "종목": ticker,
                    "조건": label,
                    "인출포함수익률(%)": meta["total_return_pct"],
                    "총수익률(%)": metrics["총수익률(%)"],
                    "계좌MDD(%)": meta["account_mdd_pct"],
                    "총자산MDD(%)": meta["total_mdd_pct"],
                    "샤프비율": metrics["샤프비율"],
                    "매수/매도": f"{metrics['매수체결']}/{metrics['매도체결']}",
                    "인출체결": meta["withdraw_fills"],
                    "인출수입($)": meta["withdraw_income"],
                    "최종건강도(%)": metrics["최종건강도(%)"],
                }
            )

    if not rows:
        return
    tbl = pd.DataFrame(rows)
    print(
        f"\n=== 인출 신호 비교 | {period} | M={BAND_M} | "
        f"인출 = 매도수량만큼 종가 매도 후 수입 인출 ==="
    )
    print(tbl.to_string(index=False))
    tbl.to_csv("atr_withdraw_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n인출 신호 비교 결과가 'atr_withdraw_comparison.csv'로 저장되었습니다.")


def main() -> None:
    parser = argparse.ArgumentParser(description="ATR14 LOC 백테스트·검증 통합")
    parser.add_argument(
        "--only",
        choices=["all", "sweep", "m", "regime", "band", "withdraw"],
        default="all",
        help="실행할 섹션 (기본 all)",
    )
    parser.add_argument("--band-tickers", type=str, default="SOXL,TQQQ")
    parser.add_argument("--band-start", type=str, default=BAND_START)
    parser.add_argument("--band-end", type=str, default=BAND_END)
    args = parser.parse_args()

    load_dotenv()

    if args.only in ("all", "sweep"):
        run_base_sweep()
    if args.only in ("all", "m"):
        run_multiplier_m_comparison()
    if args.only in ("all", "regime"):
        run_regime_comparison()
    if args.only in ("all", "band"):
        tickers = [t.strip().upper() for t in args.band_tickers.split(",") if t.strip()]
        run_band_verification(tickers, args.band_start, args.band_end)
    if args.only in ("all", "withdraw"):
        tickers = [t.strip().upper() for t in args.band_tickers.split(",") if t.strip()]
        run_withdraw_comparison(tickers, WITHDRAW_PERIOD)


if __name__ == "__main__":
    main()
