"""multiplier_m(승수) 0.25 vs 0.50 비교 백테스트.

기존 atr_core_backtest.py 의 후보 조합·복합 점수를 그대로 쓰고,
multiplier_m 만 바꿔 동일 조건에서 비교한다.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import vectorbt as vbt

from atr_core_backtest import (
    ATR_PERIOD,
    INIT_B,
    INIT_C,
    INIT_N,
    KEEP_MIN_ONE_SHARE,
    PERIOD,
    TICKER_CANDIDATES,
    _compute_composite_score,
)
from atr_core_rules import (
    DEFAULT_BAND_PROFILES,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    income_for_sale,
    load_dotenv,
)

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


def simulate_with_multiplier(
    ticker: str,
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float,
    allowed_regimes: set[str] | None = None,
    regime_pairs: dict[str, tuple[float, float]] | None = None,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    b = float(INIT_B)
    n = int(INIT_N)
    c = float(INIT_C)
    default_pair = (float(buy_mult), float(sell_mult))
    prof = DEFAULT_BAND_PROFILES.get(ticker.upper())
    cfg: dict[str, Any] = {
        "ticker": ticker,
        "lookback_period": REGIME_PERIOD if regime_pairs is not None else PERIOD,
        "atr_period": ATR_PERIOD,
        "buy_atr_mult": float(buy_mult),
        "sell_atr_mult": float(sell_mult),
        "multiplier_m": float(multiplier_m),
        "use_constant_baseline": False,
        "baseline_target": 0.0,
        "keep_min_one_share": KEEP_MIN_ONE_SHARE,
        "fill_mode": "loc",
        "band_mode": prof.mode if prof is not None else "symmetric",
        "band_clamp_low": prof.clamp_low if prof is not None else 0.5,
        "band_clamp_high": prof.clamp_high if prof is not None else 1.8,
    }
    has_regime = "REGIME" in df.columns

    first_close = float(df["Close"].iloc[0])
    init_total_capital = round(c + (n * first_close), 2)

    order_sizes = pd.Series(0.0, index=df.index, dtype=float)
    order_prices = pd.Series(float("nan"), index=df.index, dtype=float)
    if n > 0:
        order_sizes.iloc[0] = float(n)
        order_prices.iloc[0] = first_close

    buy_fills = sell_fills = sub_35_days = 0

    for i in range(1, len(df)):
        idx = df.index[i]
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR"].iloc[i - 1])
        day_close = float(df["Close"].iloc[i])
        if prev_close <= 0 or prev_atr <= 0:
            continue

        reg_raw = df["REGIME"].iloc[i] if has_regime else None
        reg = reg_raw if isinstance(reg_raw, str) else None
        if allowed_regimes is not None and reg not in allowed_regimes:
            continue
        cur_buy, cur_sell = default_pair
        if regime_pairs is not None and reg in regime_pairs:
            cur_buy, cur_sell = regime_pairs[reg]
        cfg["buy_atr_mult"] = float(cur_buy)
        cfg["sell_atr_mult"] = float(cur_sell)

        plan = compute_order_levels(
            baseline=b, shares=n, cash=c,
            ref_close=prev_close, ref_atr=prev_atr, cfg=cfg,
        )
        health_val = float(plan["health"])
        if health_val < 0.35:
            sub_35_days += 1

        buy_qty = int(plan["buy_qty"])
        buy_limit = float(plan["buy_limit"])
        sell_qty = int(plan["sell_qty"])
        sell_limit = float(plan["sell_limit"])

        if buy_qty > 0 and buy_limit > 0 and day_close > 0 and day_close <= buy_limit:
            actual_qty = min(buy_qty, int(c // day_close))
            if actual_qty > 0:
                c = round(c - round(actual_qty * day_close, 2), 2)
                n += actual_qty
                order_sizes.loc[idx] = float(actual_qty)
                order_prices.loc[idx] = day_close
                buy_fills += 1
        elif sell_qty > 0 and sell_limit > 0 and day_close >= sell_limit:
            proceeds = round(sell_qty * day_close, 2)
            income = round(float(income_for_sale(proceeds, health_val)), 2)
            c = round(c + max(0.0, round(proceeds - income, 2)), 2)
            n -= sell_qty
            order_sizes.loc[idx] = float(-sell_qty)
            order_prices.loc[idx] = day_close
            sell_fills += 1

    final_h_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0
    return order_sizes, order_prices, {
        "init_capital": init_total_capital,
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "sub_35_days": sub_35_days,
        "final_b": round(b, 2),
        "final_c": round(c, 2),
        "final_n": n,
        "final_h_pct": final_h_pct,
    }


def run_sweep(ticker: str, pairs: list[tuple[float, float]], m_vals: list[float]) -> pd.DataFrame:
    df = attach_wilder_atr(fetch_ohlc(ticker, PERIOD), ATR_PERIOD)
    close = df["Close"]
    rows: list[dict[str, Any]] = []

    for m_val in m_vals:
        for buy_m, sell_m in pairs:
            sizes, prices, meta = simulate_with_multiplier(ticker, df, buy_m, sell_m, m_val)
            pf = vbt.Portfolio.from_orders(
                close=close,
                size=sizes,
                price=prices.fillna(close),
                init_cash=meta["init_capital"],
                fees=0.0,
                freq="1D",
            )
            rows.append(
                {
                    "종목": ticker,
                    "M": m_val,
                    "조합": f"Buy={buy_m:.2f} / Sell={sell_m:.2f}",
                    "총수익률(%)": round(float(pf.total_return()) * 100.0, 2),
                    "최대낙폭(%)": round(float(pf.max_drawdown()) * 100.0, 2),
                    "샤프비율": round(float(pf.sharpe_ratio()), 2),
                    "매수체결": meta["buy_fills"],
                    "매도체결": meta["sell_fills"],
                    "H<35%일수": meta["sub_35_days"],
                    "최종건강도(%)": meta["final_h_pct"],
                    "최종현금($)": meta["final_c"],
                }
            )

    tbl = pd.DataFrame(rows)
    tbl["_score"] = tbl.apply(_compute_composite_score, axis=1)
    return tbl


def _portfolio_metrics(
    df: pd.DataFrame,
    ticker: str,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float,
    **kwargs: Any,
) -> dict[str, Any]:
    sizes, prices, meta = simulate_with_multiplier(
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
    return {
        "총수익률(%)": round(float(pf.total_return()) * 100.0, 2),
        "최대낙폭(%)": round(float(pf.max_drawdown()) * 100.0, 2),
        "샤프비율": round(float(pf.sharpe_ratio()), 2),
        "매수체결": meta["buy_fills"],
        "매도체결": meta["sell_fills"],
        "H<35%일수": meta["sub_35_days"],
        "최종건강도(%)": meta["final_h_pct"],
        "최종현금($)": meta["final_c"],
    }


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
            m = _portfolio_metrics(
                df, ticker, buy_m, sell_m, multiplier_m,
                allowed_regimes={regime},
            )
            row = pd.Series({**m, "총수익률(%)": m["총수익률(%)"]})
            score = _compute_composite_score(row)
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
        fixed_m = _portfolio_metrics(win, ticker, b, s, multiplier_m, regime_pairs=None)
        reg_m = _portfolio_metrics(
            win, ticker, b, s, multiplier_m, regime_pairs=mapping
        )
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


def main() -> None:
    load_dotenv()
    all_tables: list[pd.DataFrame] = []

    for ticker, pairs in TICKER_CANDIDATES.items():
        tbl = run_sweep(ticker, pairs, MULTIPLIERS)
        all_tables.append(tbl)
        print(f"\n=== [{ticker}] multiplier_m 0.25 vs 0.50 ===")
        print(tbl.drop(columns=["_score"]).to_string(index=False))
        print("\n--- M 별 최고 점수 조합 ---")
        for m_val in MULTIPLIERS:
            sub = tbl[tbl["M"] == m_val]
            best = sub.sort_values("_score", ascending=False).iloc[0]
            score = float(best["_score"])  # type: ignore[arg-type]
            print(
                f"[{ticker}] M={m_val:.2f} → {best['조합']} | "
                f"수익률 {best['총수익률(%)']}% | MDD {best['최대낙폭(%)']}% | "
                f"샤프 {best['샤프비율']} | 건강도 {best['최종건강도(%)']}% | "
                f"점수 {score:.2f}"
            )

    combined = pd.concat(all_tables, ignore_index=True)
    combined.to_csv("atr_multiplier_m_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n비교 결과가 'atr_multiplier_m_comparison.csv'로 저장되었습니다.")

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


if __name__ == "__main__":
    main()