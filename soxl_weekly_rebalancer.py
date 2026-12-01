import yfinance as yf
import pandas as pd
import numpy as np
import os
import requests
from datetime import datetime, timedelta

# ====================== 설정 ======================
TICKER = "SOXL"
VOL_WINDOW = 20

# 기본 시그마 배수 (중심값)
BASE_SELL_SIGMA = 3.0
BASE_BUY_SIGMA = 4.6

# 시그마 배수가 움직일 수 있는 범위
SELL_SIGMA_RANGE = (2.4, 3.6)     # 최소 2.4 ~ 최대 3.6
BUY_SIGMA_RANGE = (3.8, 5.4)      # 최소 3.8 ~ 최대 5.4

# 비중 계단식
BANDS = [
    (0.00, 0.50, 0.65),
    (0.50, 0.70, 0.50),
    (0.70, 0.90, 0.35),
    (0.90, 10.0, 0.20),
]
# ==================================================


def get_data(ticker: str, window: int = 20):
    end = datetime.today()
    start = end - timedelta(days=window * 4)
    
    df = yf.download(ticker, start=start, end=end, progress=False)
    if df.empty:
        raise ValueError(f"{ticker} 데이터 조회 실패")
    
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    
    log_ret = np.log(close / close.shift(1)).dropna()
    
    daily_vol = float(log_ret.tail(window).std())          # 최근 20일 일간 변동성
    ann_vol = daily_vol * np.sqrt(252)
    last_price = float(close.iloc[-1])
    
    # 조금 더 긴 기간 평균 변동성 (시그마 조정용)
    longer_vol = float(log_ret.tail(60).std()) if len(log_ret) >= 60 else daily_vol
    
    return last_price, daily_vol, ann_vol, longer_vol


def adaptive_sigma(base: float, current_vol: float, longer_vol: float, 
                   min_sigma: float, max_sigma: float) -> float:
    """
    최근 변동성이 평균보다 높으면 시그마 배수를 줄이고,
    낮으면 시그마 배수를 늘리는 방식
    """
    if longer_vol == 0:
        return base
    
    # 변동성 비율 (1.0이 평균)
    vol_ratio = current_vol / longer_vol
    
    # 변동성이 높을수록 배수를 줄임 (과한 타겟 방지)
    # 예: vol_ratio 1.3 → 배수 약 10% 감소
    adjustment = 1.0 / (0.7 + 0.3 * vol_ratio)
    
    sigma = base * adjustment
    return max(min_sigma, min(max_sigma, sigma))


def get_target_weight(ann_vol: float) -> float:
    for low, high, weight in BANDS:
        if low <= ann_vol < high:
            return weight
    return 0.20


def calculate_limits(price: float, daily_vol: float, sell_sigma: float, buy_sigma: float):
    sell_price = price * (1 + sell_sigma * daily_vol)
    buy_price = price * (1 - buy_sigma * daily_vol)
    
    # 안전장치
    buy_price = max(buy_price, price * 0.35)
    
    return round(sell_price, 2), round(buy_price, 2)


def send_discord(webhook_url: str, content: str):
    if not webhook_url:
        print(content)
        return
    try:
        requests.post(webhook_url, json={
            "content": content,
            "username": "SOXL Core Position Bot"
        }, timeout=10)
        print("Discord 알림 전송 완료")
    except Exception as e:
        print(f"Discord 전송 실패: {e}")


def main():
    today = datetime.now()
    print("=" * 60)
    print(f"SOXL Core Position | {today.strftime('%Y-%m-%d %H:%M')}")
    print("=" * 60)
    
    try:
        price, daily_vol, ann_vol, longer_vol = get_data(TICKER, VOL_WINDOW)
    except Exception as e:
        msg = f"❌ 데이터 조회 실패\n{e}"
        print(msg)
        send_discord(os.getenv("DISCORD_WEBHOOK"), msg)
        return
    
    # 시그마 배수 롤링 계산
    sell_sigma = adaptive_sigma(
        BASE_SELL_SIGMA, daily_vol, longer_vol, 
        *SELL_SIGMA_RANGE
    )
    buy_sigma = adaptive_sigma(
        BASE_BUY_SIGMA, daily_vol, longer_vol, 
        *BUY_SIGMA_RANGE
    )
    
    sell_price, buy_price = calculate_limits(price, daily_vol, sell_sigma, buy_sigma)
    weight = get_target_weight(ann_vol)
    
    sell_pct = (sell_price / price - 1) * 100
    buy_pct = (buy_price / price - 1) * 100
    
    message = f"""**SOXL 코어 포지션 일일 리포트**
날짜: {today.strftime('%Y-%m-%d')}

**현재 상태**
• SOXL 종가: `${price:.2f}`
• 20일 연율 변동성: **{ann_vol:.1%}**
• 일일 변동성: {daily_vol*100:.2f}%

**롤링 시그마 배수**
• 매도 시그마: **{sell_sigma:.2f}σ**
• 매수 시그마: **{buy_sigma:.2f}σ**

**지정가 주문 제안**
• 매도 지정가: **`${sell_price:.2f}`**  (+{sell_pct:.1f}%)
• 매수 지정가: **`${buy_price:.2f}`**  ({buy_pct:.1f}%)

**비중 제안**
• 권장 SOXL 비중: **{weight:.0%}**
• 권장 현금 비중: **{1 - weight:.0%}**

→ 위 지정가로 주문을 걸어두는 것을 권장합니다."""

    print(message)
    send_discord(os.getenv("DISCORD_WEBHOOK"), message)


if __name__ == "__main__":
    main()