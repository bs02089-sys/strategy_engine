import math
import os
from datetime import datetime

import requests
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

# =====================================================================
# [매일 직접 수정하는 포지션 상태 입력값 - 인포그래픽 기준]
# LS증권 정수 주문 환경 적용 버전
# =====================================================================
TICKER = "SOXL"
BASELINE_B = 10000.0        # B: Baseline ($)
SHARES_N = 200.0            # N: 보유주식수 (정수)
OPERATING_CASH_C = 10000.0  # C: 운영현금 ($)
MULTIPLIER_M = 0.50         # M: 거래 강도 배수 (기본 0.50)

ATR_PERIOD = 14
BUY_ATR_MULT = 2.0
SELL_ATR_MULT = 0.5
# =====================================================================

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK", "").strip()


def fetch_daily_market_data(ticker: str, period: int = 14) -> tuple[float, float]:
    """
    실행 시점 기준 최신 일봉 데이터를 받아와 최신 종가와 14일 ATR(와일더 평활법)을 반환합니다.
    """
    df = yf.download(
        ticker.upper(),
        period="3mo",
        interval="1d",
        auto_adjust=True,
        progress=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"[{ticker.upper()}] 일봉 데이터를 불러오지 못했습니다.")

    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    df = df.dropna(subset=["High", "Low", "Close"])
    if len(df) < period + 1:
        raise ValueError(f"ATR 계산에 필요한 일봉 데이터가 부족합니다. (현재 {len(df)}일)")

    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs: list[float] = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    atr = sum(trs[:period]) / float(period)
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / float(period)

    last_close = closes[-1]
    return round(last_close, 4), round(atr, 4)


def calc_position_trading_plan(
    baseline_b: float,
    shares_n: float,
    operating_cash_c: float,
    price: float,
    atr_14: float,
    multiplier_m: float = 0.50,
    buy_mult: float = 2.0,
    sell_mult: float = 0.5,
) -> dict[str, float]:
    if shares_n <= 0:
        raise ValueError("보유주식수(N)는 0보다 커야 균형가격(E)을 계산할 수 있습니다.")
    if price <= 0:
        raise ValueError("현재가/기준가(Price)는 0보다 커야 합니다.")

    ops_target = baseline_b
    equilibrium_e = baseline_b / shares_n

    buy_limit = max(0.01, equilibrium_e - (buy_mult * atr_14))
    sell_limit = equilibrium_e + (sell_mult * atr_14)

    atr_pct = atr_14 / price
    target_trade_t = baseline_b * atr_pct * multiplier_m

    health_h = min(1.0, max(0.0, operating_cash_c / ops_target)) if ops_target > 0 else 0.0
    buy_factor_bm = min(1.0, health_h + 0.35)
    buy_budget = target_trade_t * buy_factor_bm

    # 정수 주 단위 내림(floor) 계산
    raw_buy_qty = buy_budget / buy_limit if buy_limit > 0 else 0.0
    raw_sell_qty = target_trade_t / sell_limit if sell_limit > 0 else 0.0

    buy_qty = int(math.floor(raw_buy_qty))
    sell_qty = min(int(shares_n), int(math.floor(raw_sell_qty)))

    est_sell_proceeds = sell_qty * sell_limit
    if health_h >= 0.50:
        est_income = est_sell_proceeds * 0.50 * health_h
    else:
        est_income = 0.0
    est_cash_retained = max(0.0, est_sell_proceeds - est_income)

    return {
        "baseline_b": round(baseline_b, 2),
        "ops_target": round(ops_target, 2),
        "shares_n": int(shares_n),
        "operating_cash_c": round(operating_cash_c, 2),
        "price": round(price, 2),
        "atr_14": round(atr_14, 2),
        "atr_pct": round(atr_pct * 100.0, 2),
        "equilibrium_e": round(equilibrium_e, 2),
        "buy_limit": round(buy_limit, 2),
        "sell_limit": round(sell_limit, 2),
        "target_trade_t": round(target_trade_t, 2),
        "health_h": round(health_h * 100.0, 1),
        "buy_factor_bm": round(buy_factor_bm, 4),
        "buy_budget": round(buy_budget, 2),
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
        "est_income": round(est_income, 2),
        "est_cash_retained": round(est_cash_retained, 2),
    }


def send_trading_alert(ticker: str, plan: dict[str, float]) -> bool:
    if not WEBHOOK_URL:
        raise ValueError("환경변수 DISCORD_WEBHOOK이 설정되어 있지 않습니다.")

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    content = (
        f"**{ticker.upper()}** ({now_str} · 종가: **${plan['price']:,.2f}** | ATR14: **${plan['atr_14']:,.2f}** / {plan['atr_pct']:.2f}%)\n"
        f"• 균형가격(E): **${plan['equilibrium_e']:,.2f}** (B: ${plan['baseline_b']:,.2f} / N: {plan['shares_n']}주)\n"
        f"• **매수 지정가:** **${plan['buy_limit']:,.2f}** → 주문 수량: **{plan['buy_qty']}주** (예산: ${plan['buy_budget']:,.2f}, BM: {plan['buy_factor_bm']:.2f})\n"
        f"• **매도 지정가:** **${plan['sell_limit']:,.2f}** → 주문 수량: **{plan['sell_qty']}주** (목표 T: ${plan['target_trade_t']:,.2f})\n"
        f"• 현금 건강도(H): **{plan['health_h']:.1f}%** (C: ${plan['operating_cash_c']:,.2f}) | 매도 시 예상 Income: **${plan['est_income']:,.2f}** / 잔류현금: **${plan['est_cash_retained']:,.2f}**"
    )

    resp = requests.post(WEBHOOK_URL, json={"content": content}, timeout=10)
    resp.raise_for_status()
    return True


if __name__ == "__main__":
    last_close, atr_14 = fetch_daily_market_data(ticker=TICKER, period=ATR_PERIOD)
    plan = calc_position_trading_plan(
        baseline_b=BASELINE_B,
        shares_n=SHARES_N,
        operating_cash_c=OPERATING_CASH_C,
        price=last_close,
        atr_14=atr_14,
        multiplier_m=MULTIPLIER_M,
        buy_mult=BUY_ATR_MULT,
        sell_mult=SELL_ATR_MULT,
    )

    print(
        f"종가: ${plan['price']:,.2f} | ATR(14): ${plan['atr_14']:,.2f} ({plan['atr_pct']:.2f}%) | "
        f"E: ${plan['equilibrium_e']:,.2f} | Buy: ${plan['buy_limit']:,.2f} ({plan['buy_qty']}주) | "
        f"Sell: ${plan['sell_limit']:,.2f} ({plan['sell_qty']}주) | H: {plan['health_h']:.1f}%"
    )

    send_trading_alert(ticker=TICKER, plan=plan)