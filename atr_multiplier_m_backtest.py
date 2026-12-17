"""multiplier_m(승수) 0.25 vs 0.50 비교 백테스트.

기존 atr_core_backtest.py 의 후보 조합·복합 점수를 그대로 쓰고,
multiplier_m 만 바꿔 동일 조건에서 비교한다.
"""

from __future__ import annotations

from typing import Any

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
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    income_for_sale,
    load_dotenv,
)

MULTIPLIERS = [0.25, 0.50]


def simulate_with_multiplier(
    ticker: str,
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
    multiplier_m: float,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    b = float(INIT_B)
    n = int(INIT_N)
    c = float(INIT_C)
    cfg = {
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
    }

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
            best = sub.loc[sub["_score"].idxmax()]
            print(
                f"[{ticker}] M={m_val:.2f} → {best['조합']} | "
                f"수익률 {best['총수익률(%)']}% | MDD {best['최대낙폭(%)']}% | "
                f"샤프 {best['샤프비율']} | 건강도 {best['최종건강도(%)']}% | "
                f"점수 {best['_score']:.2f}"
            )

    combined = pd.concat(all_tables, ignore_index=True)
    combined.to_csv("atr_multiplier_m_comparison.csv", index=False, encoding="utf-8-sig")
    print("\n비교 결과가 'atr_multiplier_m_comparison.csv'로 저장되었습니다.")


if __name__ == "__main__":
    main()
