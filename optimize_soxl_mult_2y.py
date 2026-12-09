import math
import pandas as pd
import vectorbt as vbt
import yfinance as yf

TICKER = "SOXL"
LOOKBACK_PERIOD = "2y"  # 실행 시점 기준 최근 2년 자동 반영
ATR_PERIOD = 14
MULTIPLIER_M = 0.50

# 현금 고갈 방지를 위한 최소 현금건강도 기준 (%)
MIN_HEALTH_PCT = 15.0

BUY_MULTS = [1.5, 2.0, 2.5, 3.0]
SELL_MULTS = [0.50, 0.75, 1.00, 1.25, 1.50]

INIT_B = 10000.0
INIT_N = 200.0
INIT_C = 10000.0


def fetch_soxl_recent_2y(ticker: str = TICKER, period: str = LOOKBACK_PERIOD) -> pd.DataFrame:
    df = yf.download(
        ticker,
        period=period,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"{ticker} 일봉 데이터를 불러오지 못했습니다.")
    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    df = df[["Open", "High", "Low", "Close"]].dropna().copy()
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]

    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs = [float("nan")]
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    atr_series = [float("nan")] * len(closes)
    if len(closes) > ATR_PERIOD:
        first_atr = sum(trs[1 : ATR_PERIOD + 1]) / float(ATR_PERIOD)
        atr_series[ATR_PERIOD] = first_atr
        curr_atr = first_atr
        for i in range(ATR_PERIOD + 1, len(closes)):
            curr_atr = (curr_atr * (ATR_PERIOD - 1) + trs[i]) / float(ATR_PERIOD)
            atr_series[i] = curr_atr

    df["ATR14"] = atr_series
    return df.dropna(subset=["ATR14"]).copy()


def simulate_pair_orders(
    df: pd.DataFrame,
    buy_mult: float,
    sell_mult: float,
) -> tuple[pd.Series, pd.Series, dict[str, float]]:
    b = INIT_B
    n = INIT_N
    c = INIT_C

    init_total_capital = c + (n * float(df["Close"].iloc[0]))
    order_sizes = pd.Series(0.0, index=df.index, dtype=float)
    order_prices = pd.Series(float("nan"), index=df.index, dtype=float)

    buy_fills = 0
    sell_fills = 0

    for i in range(1, len(df)):
        idx = df.index[i]
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR14"].iloc[i - 1])
        day_low = float(df["Low"].iloc[i])
        day_high = float(df["High"].iloc[i])

        if n <= 0 or prev_close <= 0 or prev_atr <= 0:
            continue

        e_price = b / n
        buy_limit = max(0.01, e_price - (buy_mult * prev_atr))
        sell_limit = e_price + (sell_mult * prev_atr)

        atr_pct = prev_atr / prev_close
        target_t = b * atr_pct * MULTIPLIER_M

        health_h = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
        buy_bm = min(1.0, health_h + 0.35)
        buy_budget = target_t * buy_bm

        raw_buy_qty = int(math.floor(buy_budget / buy_limit)) if buy_limit > 0 else 0
        max_affordable_qty = int(math.floor(c / buy_limit)) if buy_limit > 0 else 0
        buy_qty = min(raw_buy_qty, max_affordable_qty)

        sell_qty = (
            min(int(n), int(math.floor(target_t / sell_limit)))
            if sell_limit > 0
            else 0
        )

        if buy_qty > 0 and day_low <= buy_limit:
            buy_cost = buy_qty * buy_limit
            b = round(b + (buy_cost * 0.10), 2)
            c = round(c - buy_cost, 2)
            n = round(n + buy_qty, 4)
            order_sizes.loc[idx] = float(buy_qty)
            order_prices.loc[idx] = buy_limit
            buy_fills += 1

        elif sell_qty > 0 and day_high >= sell_limit:
            health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            proceeds = sell_qty * sell_limit
            income = proceeds * 0.50 * health_before if health_before >= 0.50 else 0.0
            retained = max(0.0, proceeds - income)
            c = round(c + retained, 2)
            n = round(n - sell_qty, 4)
            order_sizes.loc[idx] = float(-sell_qty)
            order_prices.loc[idx] = sell_limit
            sell_fills += 1

    final_h_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0
    return order_sizes, order_prices, {
        "init_capital": init_total_capital,
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "final_b": round(b, 2),
        "final_c": round(c, 2),
        "final_n": round(n, 4),
        "final_h_pct": final_h_pct,
    }


def main() -> None:
    df = fetch_soxl_recent_2y()
    close = df["Close"]

    print(f"데이터 구간: {df.index[0].date()} ~ {df.index[-1].date()} (총 {len(df)}거래일)\n")

    records: list[dict] = []
    portfolios: dict[str, vbt.Portfolio] = {}

    for buy_m in BUY_MULTS:
        for sell_m in SELL_MULTS:
            label = f"Buy={buy_m:.1f} / Sell={sell_m:.2f}"
            sizes, prices, meta = simulate_pair_orders(df, buy_m, sell_m)
            exec_price = prices.fillna(close)

            pf = vbt.Portfolio.from_orders(
                close=close,
                size=sizes,
                price=exec_price,
                init_cash=meta["init_capital"],
                fees=0.0,
                freq="1D",
            )
            portfolios[label] = pf

            sharpe = float(pf.sharpe_ratio())
            tot_ret = float(pf.total_return()) * 100.0
            mdd = float(pf.max_drawdown()) * 100.0
            h_pct = meta["final_h_pct"]

            records.append(
                {
                    "조합": label,
                    "buy_mult": buy_m,
                    "sell_mult": sell_m,
                    "현금조건충족": h_pct >= MIN_HEALTH_PCT,
                    "샤프비율": round(sharpe, 2),
                    "총수익률(%)": round(tot_ret, 2),
                    "최대낙폭(%)": round(mdd, 2),
                    "매수체결": meta["buy_fills"],
                    "매도체결": meta["sell_fills"],
                    "최종현금건강도(%)": h_pct,
                    "최종C($)": meta["final_c"],
                }
            )

    res_df = pd.DataFrame(records)

    # 1순위: 현금건강도 조건 충족 여부, 2순위: 샤프비율, 3순위: 총수익률
    ranked_df = res_df.sort_values(
        by=["현금조건충족", "샤프비율", "총수익률(%)"],
        ascending=[False, False, False],
    ).reset_index(drop=True)

    print("=== 최근 2년 승수 조합 순위 ===")
    print(
        ranked_df[
            [
                "조합",
                "현금조건충족",
                "샤프비율",
                "총수익률(%)",
                "최대낙폭(%)",
                "매수체결",
                "매도체결",
                "최종현금건강도(%)",
                "최종C($)",
            ]
        ].to_string(index=False)
    )

    best = ranked_df.iloc[0]
    print("\n--- 추천 최적 조합 ---")
    print(
        f"추천 승수: {best['조합']} | "
        f"샤프비율: {best['샤프비율']} | "
        f"총수익률: {best['총수익률(%)']}% | "
        f"최종 현금건강도: {best['최종현금건강도(%)']}%"
    )
    print(
        f"`soxl_core_position.py` 반영 값 -> "
        f"BUY_ATR_MULT = {best['buy_mult']:.1f}, SELL_ATR_MULT = {best['sell_mult']:.2f}"
    )

    portfolios[best["조합"]].plot().show()


if __name__ == "__main__":
    main()