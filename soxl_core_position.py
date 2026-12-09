import json
import math
from pathlib import Path
import pandas as pd
import yfinance as yf

TICKER = "SOXL"
LOOKBACK_PERIOD = "2y"
ATR_PERIOD = 14

# 매수 / 매도 지정가 ATR 승수
BUY_ATR_MULT = 2.0
SELL_ATR_MULT = 1.50

# @EBvek1 새 게시글 기준: 변동성 기반 주문 규모 승수 (기본 0.5 = half-ATR)
MULTIPLIER_M = 0.50

# Baseline 고정 여부 (True: 일정 기준선 유지, False: 기존 누적 기준선 b 사용)
USE_CONSTANT_BASELINE = True
BASELINE_TARGET = 10000.0

# 기본 초기값 (soxl_portfolio_state.json이 없을 때 사용)
DEFAULT_B = 10000.0
DEFAULT_N = 200.0
DEFAULT_C = 10000.0

STATE_FILE_PATH = Path("soxl_portfolio_state.json")


def load_portfolio_state(path: Path = STATE_FILE_PATH) -> tuple[float, float, float]:
    """soxl_portfolio_state.json에서 baseline_b, shares_n, operating_cash_c를 읽습니다."""
    if not path.exists():
        return DEFAULT_B, DEFAULT_N, DEFAULT_C

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    b = float(data.get("baseline_b", DEFAULT_B))
    n = float(data.get("shares_n", DEFAULT_N))
    c = float(data.get("operating_cash_c", DEFAULT_C))
    return b, n, c


def fetch_soxl_data(ticker: str = TICKER, period: str = LOOKBACK_PERIOD) -> pd.DataFrame:
    """SOXL 일봉 데이터를 내려받고 14일 Wilder ATR 및 ATR%를 계산합니다."""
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
    df = df.dropna(subset=["ATR14"]).copy()
    df["ATR_PCT"] = df["ATR14"] / df["Close"]
    return df


def compute_order_plan(
    baseline_b: float,
    shares_n: float,
    cash_c: float,
    ref_close: float,
    ref_atr: float,
    buy_mult: float = BUY_ATR_MULT,
    sell_mult: float = SELL_ATR_MULT,
    multiplier_m: float = MULTIPLIER_M,
    use_constant_baseline: bool = USE_CONSTANT_BASELINE,
    baseline_target: float = BASELINE_TARGET,
) -> dict[str, float | int]:
    """균형가격(E), 매수·매도 지정가, ATR 기반 주문규모(Transaction Size) 및 주문주수를 계산합니다."""
    effective_baseline = baseline_target if use_constant_baseline else baseline_b
    e_price = (effective_baseline / shares_n) if shares_n > 0 else 0.0

    buy_limit = round(max(0.01, e_price - (buy_mult * ref_atr)), 2)
    sell_limit = round(e_price + (sell_mult * ref_atr), 2)

    atr_pct = (ref_atr / ref_close) if ref_close > 0 else 0.0
    tx_size = round(effective_baseline * atr_pct * multiplier_m, 2)

    raw_buy_qty = int(math.floor(tx_size / buy_limit)) if buy_limit > 0 else 0
    max_affordable_qty = int(math.floor(cash_c / buy_limit)) if buy_limit > 0 else 0
    buy_qty = min(raw_buy_qty, max_affordable_qty)
    buy_order_value = round(buy_qty * buy_limit, 2)

    sell_qty = (
        min(int(math.floor(shares_n)), int(math.floor(tx_size / sell_limit)))
        if (sell_limit > 0 and shares_n > 0)
        else 0
    )
    sell_order_value = round(sell_qty * sell_limit, 2)

    return {
        "effective_baseline": round(effective_baseline, 2),
        "e_price": round(e_price, 2),
        "atr_pct_display": round(atr_pct * 100.0, 2),
        "tx_size": tx_size,
        "buy_limit": buy_limit,
        "sell_limit": sell_limit,
        "buy_qty": buy_qty,
        "buy_order_value": buy_order_value,
        "sell_qty": sell_qty,
        "sell_order_value": sell_order_value,
    }


def simulate_backtest(
    df: pd.DataFrame,
    init_b: float,
    init_n: float,
    init_c: float,
) -> dict[str, float | int]:
    """과거 일봉 구간 기준으로 시뮬레이션을 수행합니다."""
    b = BASELINE_TARGET if USE_CONSTANT_BASELINE else init_b
    n = init_n
    c = init_c

    buy_fills = 0
    sell_fills = 0

    for i in range(1, len(df)):
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR14"].iloc[i - 1])
        day_low = float(df["Low"].iloc[i])
        day_high = float(df["High"].iloc[i])

        if n <= 0 or prev_close <= 0 or prev_atr <= 0:
            continue

        plan = compute_order_plan(
            baseline_b=b,
            shares_n=n,
            cash_c=c,
            ref_close=prev_close,
            ref_atr=prev_atr,
        )
        buy_limit = float(plan["buy_limit"])
        sell_limit = float(plan["sell_limit"])
        buy_qty = int(plan["buy_qty"])
        sell_qty = int(plan["sell_qty"])

        if buy_qty > 0 and day_low <= buy_limit:
            actual_buy_value = round(buy_qty * buy_limit, 2)
            if not USE_CONSTANT_BASELINE:
                b = round(b + (actual_buy_value * 0.10), 2)
            c = round(c - actual_buy_value, 2)
            n = round(n + buy_qty, 4)
            buy_fills += 1

        elif sell_qty > 0 and day_high >= sell_limit:
            actual_sell_value = round(sell_qty * sell_limit, 2)
            health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            income = actual_sell_value * 0.50 * health_before if health_before >= 0.50 else 0.0
            retained = max(0.0, actual_sell_value - income)
            c = round(c + retained, 2)
            n = round(n - sell_qty, 4)
            sell_fills += 1

    final_close = float(df["Close"].iloc[-1])
    total_asset = round(c + (n * final_close), 2)
    health_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0

    return {
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "final_n": round(n, 4),
        "final_c": round(c, 2),
        "final_b": round(b, 2),
        "health_pct": health_pct,
        "total_asset": total_asset,
    }


def main() -> None:
    init_b, init_n, init_c = load_portfolio_state()
    df = fetch_soxl_data()

    latest_date = df.index[-1].date()
    latest_close = float(df["Close"].iloc[-1])
    latest_atr = float(df["ATR14"].iloc[-1])

    today_plan = compute_order_plan(
        baseline_b=init_b,
        shares_n=init_n,
        cash_c=init_c,
        ref_close=latest_close,
        ref_atr=latest_atr,
    )
    sim = simulate_backtest(df, init_b, init_n, init_c)

    print(f"데이터 구간: {df.index[0].date()} ~ {latest_date} ({len(df)}거래일)")
    print(f"최근 종가: ${latest_close:.2f} | 14일 ATR: ${latest_atr:.2f} ({today_plan['atr_pct_display']}%)")
    print(
        f"기준선(Baseline): ${today_plan['effective_baseline']:,.2f} "
        f"(고정={USE_CONSTANT_BASELINE}) | 균형가격(E): ${today_plan['e_price']:.2f} | "
        f"Transaction Size: ${today_plan['tx_size']:.2f}"
    )
    print("-" * 68)
    print(
        f"매수 지정가 (Buy Limit, -{BUY_ATR_MULT}×ATR): ${today_plan['buy_limit']:.2f} "
        f"-> 주문 {today_plan['buy_qty']}주 (${today_plan['buy_order_value']:.2f})"
    )
    print(
        f"매도 지정가 (Sell Limit, +{SELL_ATR_MULT}×ATR): ${today_plan['sell_limit']:.2f} "
        f"-> 주문 {today_plan['sell_qty']}주 (${today_plan['sell_order_value']:.2f})"
    )
    print("-" * 68)
    print(
        f"[2년 시뮬레이션] 매수체결: {sim['buy_fills']}회 | 매도체결: {sim['sell_fills']}회 | "
        f"종료 N: {sim['final_n']} | 종료 C: ${sim['final_c']:.2f} | "
        f"현금건강도(H): {sim['health_pct']}% | 총자산: ${sim['total_asset']:.2f}"
    )


if __name__ == "__main__":
    main()