import yfinance as yf
import pandas as pd
import numpy as np
import os
import requests
from datetime import datetime, timedelta

# ====================== 설정 ======================
TICKER = "SOXL"
VOL_WINDOW = 20
ALLOWED_WEEKDAYS = [4]          # 금요일만 실행
MIN_WEIGHT_CHANGE = 0.08        # 참고용 (현재는 사용 안 함)

# 단순 계단식 비중 (현재 변동성만 사용)
BANDS = [
    (0.00, 0.50, 0.65),   # 변동성 50% 미만 → 65%
    (0.50, 0.70, 0.50),   # 50~70% → 50%
    (0.70, 0.90, 0.35),   # 70~90% → 35%
    (0.90, 10.0, 0.20),   # 90% 이상 → 20%
]
# ==================================================


def get_realized_volatility(ticker: str, window: int = 20) -> float:
    end = datetime.today()
    start = end - timedelta(days=window * 3)
    
    df = yf.download(ticker, start=start, end=end, progress=False)
    
    if df.empty:
        raise ValueError(f"{ticker} 데이터를 가져오지 못했습니다.")
    
    df["log_ret"] = np.log(df["Close"] / df["Close"].shift(1))
    recent_vol = df["log_ret"].tail(window).std() * np.sqrt(252)
    return float(recent_vol)


def get_target_weight(vol: float) -> float:
    for low, high, weight in BANDS:
        if low <= vol < high:
            return weight
    return 0.20


def send_discord_notification(webhook_url: str, content: str):
    if not webhook_url:
        print("Discord Webhook URL이 없습니다.")
        print(content)
        return
    
    data = {
        "content": content,
        "username": "SOXL Rebalancer"
    }
    try:
        response = requests.post(webhook_url, json=data, timeout=10)
        response.raise_for_status()
        print("Discord 알림 전송 완료")
    except Exception as e:
        print(f"Discord 알림 실패: {e}")


def main():
    today = datetime.now()
    weekday = today.weekday()
    
    print("=" * 60)
    print(f"SOXL Rebalancer | {today.strftime('%Y-%m-%d %H:%M')}")
    print("=" * 60)
    
    # 금요일만 실행
    if weekday not in ALLOWED_WEEKDAYS:
        print(f"오늘은 실행 요일이 아닙니다. (현재 요일: {weekday})")
        return
    
    try:
        current_vol = get_realized_volatility(TICKER, VOL_WINDOW)
    except Exception as e:
        error_msg = f"❌ 변동성 계산 실패\n{e}"
        print(error_msg)
        send_discord_notification(os.getenv("DISCORD_WEBHOOK"), error_msg)
        return
    
    target_weight = get_target_weight(current_vol)
    
    message = f"""**SOXL + Cash 주간 리밸런싱 리포트**
날짜: {today.strftime('%Y-%m-%d')} (금요일)

• 최근 {VOL_WINDOW}일 실현 변동성: **{current_vol:.1%}**
• 제안 SOXL 비중: **{target_weight:.0%}**
• 제안 현금 비중: **{1 - target_weight:.0%}**

→ 위 비중으로 조정하는 것을 고려하세요."""

    print(message)
    send_discord_notification(os.getenv("DISCORD_WEBHOOK"), message)


if __name__ == "__main__":
    main()