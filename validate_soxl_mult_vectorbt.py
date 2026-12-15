import math
import pandas as pd
import vectorbt as vbt
import yfinance as yf

TICKER = "SOXL"
PERIOD = "2y"
ATR_PERIOD = 14
MULTIPLIER_M = 0.50

# 비교해 볼 매수/매도 승수 조합 (buy_mult, sell_mult)
CANDIDATE_PAIRS: list[tuple[float, float]] = [
    (1.5, 0.50),
    (2.0, 0.50),  # 현재 스크립트 비교 기준 조합
    (2.0, 0.75),
    (2.0, 1.00),
    (2.5, 0.50),
    (2.5, 1.00),
    (3.0, 1.50),  # 카드 기본 승수 조합
]

INIT_B = 10000.0
INIT_N = 200.0
INIT_C = 10000.0


def fetch_soxl_daily(ticker: str = TICKER, period: str = PERIOD) -> pd.DataFrame:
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

    # 14일 Wilder ATR 계산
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
    """
    전일 종가 및 전일 ATR14 기준으로 당일 지정가(Buy / Sell)와 목표 주문수량을 산출하고,
    초기 현금(INIT_C)과 초기 수량(INIT_N) 기준으로 정산 가능한 수량만 반영합니다.
    """
    b = INIT_B
    n = INIT_N
    c = INIT_C

    first_close = float(df["Close"].iloc[0])
    init_total_capital = round(c + (n * first_close), 2)

    order_sizes = pd.Series(0.0, index=df.index, dtype=float)
    order_prices = pd.Series(float("nan"), index=df.index, dtype=float)

    # vectorbt에 초기 보유 수량(INIT_N)을 첫 봉 종가로 진입 반영
    if n > 0:
        order_sizes.iloc[0] = float(n)
        order_prices.iloc[0] = first_close

    buy_fills = 0
    sell_fills = 0

    for i in range(1, len(df)):
        idx = df.index[i]
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR14"].iloc[i - 1])
        day_low = float(df["Low"].iloc[i])
        day_high = float(df["High"].iloc[i])

        if prev_close <= 0 or prev_atr <= 0:
            continue

        e_price = (b / n) if n > 0 else prev_close
        buy_limit = max(0.01, e_price - (buy_mult * prev_atr))
        sell_limit = e_price + (sell_mult * prev_atr)

        atr_pct = prev_atr / prev_close
        target_t = b * atr_pct * MULTIPLIER_M

        health_h = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
        buy_bm = min(1.0, health_h + 0.35)
        buy_budget = target_t * buy_bm

        raw_buy_qty = int(math.floor(buy_budget / buy_limit)) if buy_limit > 0 else 0
        max_affordable_qty = int(math.floor(c / buy_limit)) if buy_limit > 0 else 0
        buy_qty = max(0, min(raw_buy_qty, max_affordable_qty))

        avail_sell_qty = int(math.floor(n))
        raw_sell_qty = int(math.floor(target_t / sell_limit)) if sell_limit > 0 else 0
        sell_qty = max(0, min(avail_sell_qty, raw_sell_qty))

        # 당일 저가가 매수 지정가 이하로 내려가면 매수 체결로 간주
        if buy_qty > 0 and day_low <= buy_limit:
            buy_cost = round(buy_qty * buy_limit, 2)
            if c >= buy_cost:
                b = round(b + (buy_cost * 0.10), 2)
                c = round(c - buy_cost, 2)
                n = round(n + buy_qty, 4)
                order_sizes.loc[idx] = float(buy_qty)
                order_prices.loc[idx] = buy_limit
                buy_fills += 1

        # 당일 고가가 매도 지정가 이상으로 올라가면 매도 체결로 간주 (보유 수량 한도 내)
        elif sell_qty > 0 and day_high >= sell_limit:
            health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            proceeds = round(sell_qty * sell_limit, 2)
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
    df = fetch_soxl_daily()
    close = df["Close"]

    rows: list[dict] = []
    portfolios: dict[str, vbt.Portfolio] = {}

    for buy_m, sell_m in CANDIDATE_PAIRS:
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

        rows.append(
            {
                "조합": label,
                "총수익률(%)": round(float(pf.total_return()) * 100.0, 2),
                "최대낙폭(%)": round(float(pf.max_drawdown()) * 100.0, 2),
                "샤프비율": round(float(pf.sharpe_ratio()), 2),
                "매수체결": meta["buy_fills"],
                "매도체결": meta["sell_fills"],
                "최종현금건강도(%)": meta["final_h_pct"],
                "최종B($)": meta["final_b"],
                "최종C($)": meta["final_c"],
            }
        )

    summary_df = pd.DataFrame(rows)
    print(summary_df.to_string(index=False))

    base_label = "Buy=2.0 / Sell=0.50"
    base_pf = portfolios[base_label]
    print(f"\n--- 기준 조합({base_label}) 상세 통계 ---")
    print(base_pf.stats())
    base_pf.plot().show()


if __name__ == "__main__":
    main()