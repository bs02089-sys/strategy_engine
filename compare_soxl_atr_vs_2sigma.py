import numpy as np
import pandas as pd

from soxl_core_rules import (
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_state_and_config,
)
from soxl_tqqq_2sigma_alert import (
    MULT,
    ROUND_DOWN,
    ROUND_HALF_UP,
    SELL_MULT,
    WINDOW,
    quantize_cent,
    signal_frame,
)


def backtest_strategy_a(df: pd.DataFrame, state: dict, cfg: dict) -> dict:
    """전략 A(ATR 코어) 일봉 종가 기준 단순 시뮬레이션."""
    atr_df = attach_wilder_atr(df, int(cfg["atr_period"]))
    b = float(state["baseline_b"])
    n = float(state["shares_n"])
    c = float(state["operating_cash_c"])
    realized_income = 0.0

    for i in range(1, len(atr_df)):
        prev_row = atr_df.iloc[i - 1]
        curr_row = atr_df.iloc[i]
        plan = compute_order_levels(
            baseline_b=b,
            shares_n=n,
            cash_c=c,
            ref_close=float(prev_row["Close"]),
            ref_atr=float(prev_row["ATR"]),
            cfg=cfg,
        )
        low = float(curr_row["Low"])
        high = float(curr_row["High"])
        close = float(curr_row["Close"])

        # 매수 체결 근사 (저가가 매수 목표가 이하이고 매수수량 > 0)
        if plan["buy_qty"] > 0 and plan["buy_limit"] > 0 and low <= plan["buy_limit"]:
            cost = plan["buy_qty"] * plan["buy_limit"]
            if c >= cost:
                c -= cost
                n += plan["buy_qty"]
                if not cfg["use_constant_baseline"]:
                    b += cost * 0.10

        # 매도 체결 근사 (고가가 매도 목표가 이상이고 매도수량 > 0)
        if plan["sell_qty"] > 0 and plan["sell_limit"] > 0 and high >= plan["sell_limit"]:
            qty = min(int(n), int(plan["sell_qty"]))
            proceeds = qty * plan["sell_limit"]
            health = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            inc = proceeds * 0.50 * health if health >= 0.50 else 0.0
            realized_income += inc
            c += proceeds - inc
            n -= qty

    final_close = float(atr_df["Close"].iloc[-1])
    total_equity = c + n * final_close + realized_income
    return {
        "final_cash": round(c, 2),
        "final_shares": n,
        "realized_income": round(realized_income, 2),
        "total_equity_incl_income": round(total_equity, 2),
    }


def backtest_strategy_b(df: pd.DataFrame, initial_cash: float = 10_000.0) -> dict:
    """전략 B(롤링 시그마) 단순 비교 시뮬레이션."""
    close = df["Close"].dropna()
    frame = signal_frame(close, WINDOW, MULT).dropna(subset=["sigma"])
    cash = float(initial_cash)
    shares = 0

    for i in range(1, len(frame)):
        prev_close = float(frame["close"].iloc[i - 1])
        prev_sigma = float(frame["sigma"].iloc[i - 1])
        curr_low = float(df.loc[frame.index[i], "Low"])
        curr_high = float(df.loc[frame.index[i], "High"])

        buy_target = quantize_cent(prev_close * (1.0 - MULT * prev_sigma), ROUND_DOWN)
        sell_target = quantize_cent(prev_close * (1.0 + SELL_MULT * prev_sigma), ROUND_HALF_UP)

        # 단일 단위 기준 체결 체크 (실전 예산 규칙에 맞게 수량 산식 조정 가능)
        if buy_target > 0 and curr_low <= buy_target and cash >= buy_target:
            qty = int(cash // buy_target)
            cash -= qty * buy_target
            shares += qty
        elif sell_target > 0 and curr_high >= sell_target and shares > 0:
            cash += shares * sell_target
            shares = 0

    final_close = float(close.iloc[-1])
    return {
        "final_cash": round(cash, 2),
        "final_shares": shares,
        "total_equity": round(cash + shares * final_close, 2),
    }


if __name__ == "__main__":
    state, cfg = load_state_and_config()
    df = fetch_ohlc(str(cfg["ticker"]), str(cfg["lookback_period"]))
    print("전략 A(ATR 코어):", backtest_strategy_a(df, state, cfg))
    print("전략 B(롤링 시그마):", backtest_strategy_b(df, initial_cash=state["operating_cash_c"]))