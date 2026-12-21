from __future__ import annotations

from typing import Any

import pandas as pd
import vectorbt as vbt

from atr_core_rules import (
    DEFAULT_ATR_PERIOD,
    DEFAULT_BAND_PROFILES,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    income_for_sale,
    load_dotenv,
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


def build_sim_cfg(ticker: str, buy_mult: float, sell_mult: float) -> dict[str, Any]:
    prof = DEFAULT_BAND_PROFILES.get(ticker.upper())
    return {
        "ticker": ticker,
        "lookback_period": PERIOD,
        "atr_period": ATR_PERIOD,
        "buy_atr_mult": float(buy_mult),
        "sell_atr_mult": float(sell_mult),
        "multiplier_m": float(MULTIPLIER_M),
        "use_constant_baseline": False,
        "baseline_target": 0.0,
        "keep_min_one_share": KEEP_MIN_ONE_SHARE,
        "fill_mode": "loc",
        "band_mode": prof.mode if prof is not None else "symmetric",
        "band_clamp_low": prof.clamp_low if prof is not None else 0.5,
        "band_clamp_high": prof.clamp_high if prof is not None else 1.8,
    }


def simulate_pair_orders(
    ticker: str,
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    b = float(INIT_B)
    n = int(INIT_N)
    c = float(INIT_C)
    cfg = build_sim_cfg(ticker, buy_mult, sell_mult)

    first_close = float(df["Close"].iloc[0])
    init_total_capital = round(c + (n * first_close), 2)

    order_sizes = pd.Series(0.0, index=df.index, dtype=float)
    order_prices = pd.Series(float("nan"), index=df.index, dtype=float)

    if n > 0:
        order_sizes.iloc[0] = float(n)
        order_prices.iloc[0] = first_close

    buy_fills = 0
    sell_fills = 0
    sub_35_days = 0
    zero_health_days = 0

    for i in range(1, len(df)):
        idx = df.index[i]
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR"].iloc[i - 1])
        day_close = float(df["Close"].iloc[i])

        if prev_close <= 0 or prev_atr <= 0:
            continue

        plan = compute_order_levels(
            baseline=b,
            shares=n,
            cash=c,
            ref_close=prev_close,
            ref_atr=prev_atr,
            cfg=cfg,
        )

        health_val = float(plan["health"])
        if health_val < 0.35:
            sub_35_days += 1
        if health_val <= 0.0:
            zero_health_days += 1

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
            income = round(float(income_for_sale(proceeds, float(plan["health"]))), 2)
            retained = max(0.0, round(proceeds - income, 2))
            c = round(c + retained, 2)
            n = int(n - sell_qty)
            order_sizes.loc[idx] = float(-sell_qty)
            order_prices.loc[idx] = day_close
            sell_fills += 1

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
        },
    )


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


def run_ticker_sweep(ticker: str, pairs: list[tuple[float, float]]) -> tuple[pd.DataFrame, pd.Series]:
    raw_df = fetch_ohlc(ticker, PERIOD)
    df = attach_wilder_atr(raw_df, ATR_PERIOD)
    close = df["Close"]

    rows: list[dict[str, Any]] = []
    for buy_m, sell_m in pairs:
        label = f"Buy={buy_m:.2f} / Sell={sell_m:.2f}"
        sizes, prices, meta = simulate_pair_orders(ticker, df, buy_m, sell_m)
        exec_price = prices.fillna(close)

        pf = vbt.Portfolio.from_orders(
            close=close,
            size=sizes,
            price=exec_price,
            init_cash=meta["init_capital"],
            fees=0.0,
            freq="1D",
        )

        rows.append(
            {
                "탑픽": "",
                "종목": ticker,
                "조합": label,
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
    best_idx, best_row = select_top_pick(tbl)
    tbl.loc[best_idx, "탑픽"] = "★ TOP"
    return tbl, best_row


def main() -> None:
    load_dotenv()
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


if __name__ == "__main__":
    main()