import os
from datetime import datetime

import requests
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

# =====================================================================
# [매일 직접 수정하는 입력값]
# 추가 투입 매수 시 기존 원금과 수량을 합산한 값으로 업데이트
# =====================================================================
TICKER = "SOXL"
누적투입금 = 10000.0   # 예: 10000.0 ($10,000, 추가 매수 시 합산 금액 입력)
보유주식수 = 200.0     # 예: 200.0 (200주, 추가 매수 시 합산 수량 입력)

ATR_PERIOD = 14
BUY_ATR_MULT = 2.0
SELL_ATR_MULT = 0.5
# =====================================================================

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK", "").strip()


def fetch_daily_atr_14(ticker: str, period: int = 14) -> float:
    """
    실행 시점 기준 최신 일봉 데이터를 받아와 14일 ATR(와일더 평활법)을 자동 계산합니다.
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

    return round(atr, 4)


def calc_buy_sell_limits(
    누적투입금: float,
    보유주식수: float,
    atr_14: float,
    buy_mult: float = 2.0,
    sell_mult: float = 0.5,
) -> tuple[float, float, float]:
    """
    - 균형가격 = 누적투입금 / 보유주식수
    - 매수 지정가 = 균형가격 - (buy_mult * ATR_14)
    - 매도 지정가 = 균형가격 + (sell_mult * ATR_14)
    """
    if 보유주식수 <= 0:
        raise ValueError("보유주식수는 0보다 커야 균형가격을 계산할 수 있습니다.")

    균형가격 = 누적투입금 / 보유주식수
    매수_지정가 = round(max(0.01, 균형가격 - (buy_mult * atr_14)), 2)
    매도_지정가 = round(균형가격 + (sell_mult * atr_14), 2)
    return round(균형가격, 2), 매수_지정가, 매도_지정가


def send_price_alert(
    ticker: str,
    atr_14: float,
    균형가격: float,
    매수_지정가: float,
    매도_지정가: float,
) -> bool:
    if not WEBHOOK_URL:
        raise ValueError("환경변수 DISCORD_WEBHOOK이 설정되어 있지 않습니다.")

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    content = (
        f"**{ticker.upper()}** ({now_str} · ATR14: ${atr_14:.2f})\n"
        f"• 균형가격: **${균형가격:,.2f}**\n"
        f"• 매수 지정가: **${매수_지정가:,.2f}**\n"
        f"• 매도 지정가: **${매도_지정가:,.2f}**"
    )

    resp = requests.post(WEBHOOK_URL, json={"content": content}, timeout=10)
    resp.raise_for_status()
    return True


if __name__ == "__main__":
    atr_14 = fetch_daily_atr_14(ticker=TICKER, period=ATR_PERIOD)
    균형가격, 매수_지정가, 매도_지정가 = calc_buy_sell_limits(
        누적투입금=누적투입금,
        보유주식수=보유주식수,
        atr_14=atr_14,
        buy_mult=BUY_ATR_MULT,
        sell_mult=SELL_ATR_MULT,
    )

    print(
        f"ATR({ATR_PERIOD}): ${atr_14:.2f} | "
        f"균형가격: ${균형가격:,.2f} | "
        f"매수 지정가: ${매수_지정가:,.2f} | "
        f"매도 지정가: ${매도_지정가:,.2f}"
    )

    send_price_alert(
        ticker=TICKER,
        atr_14=atr_14,
        균형가격=균형가격,
        매수_지정가=매수_지정가,
        매도_지정가=매도_지정가,
    )