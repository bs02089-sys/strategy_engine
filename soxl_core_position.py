"""
SOXL Core Position 일일 리포트 (롤링 σ 버전)

- 매 거래일 종가가 확정되면 최근 VOL_WINDOW개 로그수익률의 표준편차(일간 σ)를
  다시 계산한다. 새 수익률이 들어오고 가장 오래된 수익률이 빠지는 롤링 방식이다.
- 지정가는 로그식으로 계산한다.
    매도 = 종가 * exp(+SELL_K * σ)
    매수 = 종가 * exp(-BUY_K  * σ)
- 과거 날짜 기준 값을 보고 싶으면 날짜를 인자로 준다. (이 경우 Discord 전송 안 함)
    python soxl_core_position.py 2026-11-30

환경변수 DISCORD_WEBHOOK 이 없으면 콘솔에만 출력한다.
"""

import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ====================== 설정 ======================
TICKER = "SOXL"
VOL_WINDOW = 60             # 롤링 윈도우 (거래일 수). 백테스트에서 체결 빈도가 가장 안정적이었던 값
HISTORY_PERIOD = "1y"       # 조회 기간 (윈도우 + 여유분 확보용)

# 일간 σ(60일) 기준 배수 (로그식).
# 백테스트(2010~2026, 목표: 매도 평균 5거래일/매수 평균 60거래일에 1회 체결)에서
# 전체 표본 k = 매도 1.13 / 매수 3.07, 전반부 k = 약 1.09 / 3.02 였다.
# 체결 빈도 목표를 바꾸면 soxl_window_backtest.py 의 TARGETS 로 다시 구할 것.
SELL_K = 1.1
BUY_K = 3.0

# 연율 변동성 구간별 권장 비중: (하한, 상한, SOXL 비중)
# 주의: 급변장에서는 연율 변동성이 300%를 넘을 수 있어 마지막 구간에 고정된다.
BANDS = [
    (0.00, 0.50, 0.65),
    (0.50, 0.70, 0.50),
    (0.70, 0.90, 0.35),
    (0.90, float("inf"), 0.20),
]

NY_TZ = ZoneInfo("America/New_York")
MARKET_CLOSE_HOUR = 16      # 뉴욕 시간 기준 정규장 마감
# ==================================================


def load_closes(ticker: str, as_of: str | None = None) -> pd.Series:
    """확정된 종가 시리즈를 반환한다. 장중 미완성 봉은 제외한다."""
    df = yf.download(
        ticker,
        period=HISTORY_PERIOD,
        interval="1d",
        auto_adjust=False,   # 지정가 계산용이므로 배당 보정하지 않은 실제 종가
        progress=False,
    )
    if df.empty:
        raise ValueError(f"{ticker} 데이터 조회 실패")

    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    close = close.dropna().astype(float)
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()

    if as_of:
        close = close[close.index <= pd.Timestamp(as_of)]
    else:
        now_ny = datetime.now(NY_TZ)
        if close.index[-1].date() == now_ny.date() and now_ny.hour < MARKET_CLOSE_HOUR:
            close = close.iloc[:-1]

    if close.empty:
        raise ValueError("기준일 이전 데이터가 없습니다.")
    return close


def compute_rolling_vol(close: pd.Series, window: int) -> dict:
    """롤링 일간 σ와, 다음 거래일에 윈도우가 어떻게 움직일지를 계산한다."""
    log_close = pd.Series(np.log(close.to_numpy()), index=close.index)
    log_ret = log_close.diff().dropna()
    if len(log_ret) < window + 1:
        raise ValueError(f"데이터 부족: 수익률 {len(log_ret)}개 (필요 {window + 1}개)")

    rolling = log_ret.rolling(window).std()
    sigma = float(rolling.iloc[-1])
    prev_sigma = float(rolling.iloc[-2])
    if not np.isfinite(sigma) or sigma <= 0:
        raise ValueError(f"변동성 계산 오류: sigma={sigma}")

    win = log_ret.iloc[-window:]
    leaving_date = win.index[0]             # 다음 거래일에 윈도우에서 빠질 수익률의 날짜
    leaving_ret = float(win.iloc[0])
    # 내일 수익률이 0%라고 가정했을 때의 σ (롤링 효과를 가늠하기 위한 참고값)
    flat_next = np.append(win.to_numpy()[1:], 0.0)
    sigma_next_flat = float(np.std(flat_next, ddof=1))

    return {
        "asof": close.index[-1],
        "price": float(close.iloc[-1]),
        "sigma": sigma,
        "prev_sigma": prev_sigma,
        "ann_vol": sigma * np.sqrt(252),
        "window_start": win.index[0],
        "leaving_date": leaving_date,
        "leaving_ret": leaving_ret,
        "sigma_next_flat": sigma_next_flat,
    }


def calculate_limits(price: float, sigma: float) -> tuple[float, float]:
    sell_price = price * np.exp(SELL_K * sigma)
    buy_price = price * np.exp(-BUY_K * sigma)
    return round(sell_price, 2), round(buy_price, 2)


def get_target_weight(ann_vol: float) -> float:
    for low, high, weight in BANDS:
        if low <= ann_vol < high:
            return weight
    raise ValueError(f"비중 구간을 찾지 못했습니다: ann_vol={ann_vol}")


def build_message(v: dict) -> str:
    price, sigma = v["price"], v["sigma"]
    sell_price, buy_price = calculate_limits(price, sigma)
    weight = get_target_weight(v["ann_vol"])

    sell_pct = (sell_price / price - 1) * 100
    buy_pct = (buy_price / price - 1) * 100
    sigma_chg = (sigma / v["prev_sigma"] - 1) * 100
    next_chg = (v["sigma_next_flat"] / sigma - 1) * 100

    return f"""**{TICKER} 코어 포지션 일일 리포트**
기준일(마지막 확정 종가): {v['asof'].strftime('%Y-%m-%d')}

**현재 상태**
• 종가: `${price:.2f}`
• {VOL_WINDOW}일 롤링 일간 σ: **{sigma * 100:.2f}%** (전일 대비 {sigma_chg:+.1f}%)
• 연율 변동성: {v['ann_vol']:.0%}

**롤링 윈도우**
• 윈도우 시작: {v['window_start'].strftime('%Y-%m-%d')}
• 다음 거래일에 빠질 수익률: {v['leaving_date'].strftime('%Y-%m-%d')} ({v['leaving_ret'] * 100:+.1f}%)
• 내일 수익률 0% 가정 시 σ: {v['sigma_next_flat'] * 100:.2f}% ({next_chg:+.1f}%)

**지정가 제안 (매도 {SELL_K}σ / 매수 {BUY_K}σ, 로그식)**
• 매도 지정가: **`${sell_price:.2f}`** ({sell_pct:+.1f}%)
• 매수 지정가: **`${buy_price:.2f}`** ({buy_pct:+.1f}%)

**비중 제안**
• 권장 {TICKER} 비중: **{weight:.0%}**
• 권장 현금 비중: **{1 - weight:.0%}**

※ 지정가는 매 거래일 σ가 롤링되며 바뀝니다. 참고용 계산이며 투자 자문이 아닙니다."""


def send_discord(webhook_url: str | None, content: str) -> bool:
    if not webhook_url:
        print("(DISCORD_WEBHOOK 없음 - 콘솔 출력만 수행)")
        return True
    try:
        r = requests.post(
            webhook_url,
            json={"content": content, "username": f"{TICKER} Core Position Bot"},
            timeout=10,
        )
        r.raise_for_status()
        print("Discord 알림 전송 완료")
        return True
    except requests.RequestException as e:
        print(f"Discord 전송 실패: {e}")
        return False


def main() -> int:
    as_of = sys.argv[1] if len(sys.argv) > 1 else None
    webhook = None if as_of else os.getenv("DISCORD_WEBHOOK")

    print("=" * 60)
    print(f"{TICKER} Core Position | 실행 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
          + (f" | 기준일 지정: {as_of}" if as_of else ""))
    print("=" * 60)

    try:
        close = load_closes(TICKER, as_of)
        vol = compute_rolling_vol(close, VOL_WINDOW)
        message = build_message(vol)
    except Exception as e:
        msg = f"❌ {TICKER} 계산 실패\n{e}"
        print(msg)
        send_discord(webhook, msg)
        return 1

    print(message)
    return 0 if send_discord(webhook, message) else 1


if __name__ == "__main__":
    sys.exit(main())