import os
from pathlib import Path

import requests
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

# ==============================================================================
# 1. 설정 (임계값 및 1·2·3차 신호 구간)
# ==============================================================================

load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK")

SCORE_THRESHOLDS = {
    "soxx_drawdown_heavy": -0.40,  # SOXX 고점 대비 -40% 이하 (+1.5점)
    "soxl_drawdown_heavy": -0.85,  # SOXL 고점 대비 -85% 이하 (+1.0점)
    "weekly_rsi_low": 35.0,        # 주봉 RSI 35 이하 (+1.0점)
    "daily_rsi_low": 30.0,         # 일봉 RSI 30 이하 (+1.0점)
    "ema_disparate_low": -0.10,    # SOXX 200 EMA 대비 -10% 이하 (+1.5점)
    "vix_high_1": 35.0,            # VIX 35 이상 (+1.0점)
    "vix_high_2": 40.0,            # VIX 40 이상 (+0.5점 추가)
    "fear_greed_extreme": 15.0,    # 공포탐욕지수 15 이하 (+1.0점)
    "drop_duration_min": 4,        # 하락 기간 4개월 이상 (+1.0점)
    "sp500_drawdown_mod": -0.10,   # S&P 500 고점 대비 -10% 이하 (+0.5점)
}

SIGNAL_STAGES = [
    {"min_score": 8.0, "stage": "3차 신호 (대바닥 구간)", "color": 0xE74C3C},
    {"min_score": 6.5, "stage": "2차 신호 (심층 바닥 구간)", "color": 0xF39C12},
    {"min_score": 5.0, "stage": "1차 신호 (초기 바닥 구간)", "color": 0x2ECC71},
    {"min_score": 0.0, "stage": "관망 (5점 미만)", "color": 0x7F8C8D},
]


# ==============================================================================
# 2. 지표 수집 및 10점 만점 계산
# ==============================================================================
def fetch_fear_and_greed() -> float:
    """CNN Fear & Greed Index 조회 (실패 시 기본값 50.0 반환)"""
    try:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code == 200:
            return float(res.json()["fear_and_greed"]["score"])
    except Exception:
        pass
    return 50.0


def calculate_rsi(series: pd.Series, period: int = 14) -> float:
    """RSI 계산"""
    delta = series.diff()
    gain = delta.where(delta > 0, 0).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs))
    return float(rsi.iloc[-1])


def evaluate_signal() -> dict:
    """시장 데이터를 수집하여 10점 만점 점수 및 1·2·3차 신호 판정"""
    closes = yf.download(
        ["SOXX", "SOXL", "^VIX", "^GSPC"], period="2y", interval="1d", progress=False
    )["Close"]

    soxx = closes["SOXX"].dropna()
    soxl = closes["SOXL"].dropna()
    vix = closes["^VIX"].dropna()
    sp500 = closes["^GSPC"].dropna()

    soxx_dd = float((soxx.iloc[-1] - soxx.max()) / soxx.max())
    soxl_dd = float((soxl.iloc[-1] - soxl.max()) / soxl.max())
    sp500_dd = float((sp500.iloc[-1] - sp500.max()) / sp500.max())

    soxx_weekly = soxx.resample("W").last().dropna()
    weekly_rsi = calculate_rsi(soxx_weekly, 14)
    daily_rsi = calculate_rsi(soxx, 14)

    ema_200 = float(soxx.ewm(span=200, adjust=False).mean().iloc[-1])
    ema_disparate = float((soxx.iloc[-1] - ema_200) / ema_200)

    vix_val = float(vix.iloc[-1])
    fn_g_val = fetch_fear_and_greed()

    max_date = soxx.idxmax()
    curr_date = soxx.index[-1]
    duration_months = (curr_date.year - max_date.year) * 12 + (curr_date.month - max_date.month)

    score = 0.0
    if soxx_dd <= SCORE_THRESHOLDS["soxx_drawdown_heavy"]:
        score += 1.5
    if soxl_dd <= SCORE_THRESHOLDS["soxl_drawdown_heavy"]:
        score += 1.0
    if weekly_rsi <= SCORE_THRESHOLDS["weekly_rsi_low"]:
        score += 1.0
    if daily_rsi <= SCORE_THRESHOLDS["daily_rsi_low"]:
        score += 1.0
    if ema_disparate <= SCORE_THRESHOLDS["ema_disparate_low"]:
        score += 1.5
    if vix_val >= SCORE_THRESHOLDS["vix_high_1"]:
        score += 1.0
    if vix_val >= SCORE_THRESHOLDS["vix_high_2"]:
        score += 0.5
    if fn_g_val <= SCORE_THRESHOLDS["fear_greed_extreme"]:
        score += 1.0
    if duration_months >= SCORE_THRESHOLDS["drop_duration_min"]:
        score += 1.0
    if sp500_dd <= SCORE_THRESHOLDS["sp500_drawdown_mod"]:
        score += 0.5

    final_score = round(min(10.0, score), 1)
    signal = next(s for s in SIGNAL_STAGES if final_score >= s["min_score"])

    return {
        "score": final_score,
        "signal": signal,
        "metrics": {
            "SOXX 낙폭": f"{soxx_dd * 100:.1f}%",
            "SOXL 낙폭": f"{soxl_dd * 100:.1f}%",
            "주봉 RSI": f"{weekly_rsi:.1f}",
            "일봉 RSI": f"{daily_rsi:.1f}",
            "SOXX 200EMA 이격": f"{ema_disparate * 100:.1f}%",
            "VIX 지수": f"{vix_val:.2f}",
            "Fear & Greed": f"{fn_g_val:.1f}",
            "하락 기간": f"{duration_months}개월",
            "S&P 500 낙폭": f"{sp500_dd * 100:.1f}%",
        },
    }


# ==============================================================================
# 3. Discord 알림 전송
# ==============================================================================
def send_discord_notification(data: dict):
    """Discord Webhook으로 신호 및 지표 전송"""
    if not DISCORD_WEBHOOK:
        print("[Warn] DISCORD_WEBHOOK이 설정되지 않아 알림을 건너뜁니다.")
        return

    score = data["score"]
    signal = data["signal"]
    metrics = data["metrics"]
    metric_summary = "\n".join([f"• **{k}**: {v}" for k, v in metrics.items()])

    payload = {
        "embeds": [
            {
                "title": "📡 SOXL 바닥 시그널 알림",
                "color": signal["color"],
                "fields": [
                    {"name": "📊 종합 점수", "value": f"**{score} / 10.0**", "inline": True},
                    {"name": "🚨 현재 신호", "value": f"**{signal['stage']}**", "inline": True},
                    {"name": "🔍 지표 현황", "value": metric_summary, "inline": False},
                ],
                "footer": {"text": "GitHub Actions 자동 시그널 알림"},
            }
        ]
    }

    res = requests.post(DISCORD_WEBHOOK, json=payload, timeout=10)
    res.raise_for_status()
    print("[Success] Discord 알림 전송 완료!")


# ==============================================================================
# 4. 실행 진입점
# ==============================================================================
def main():
    print(">>> SOXL 시그널 계산 시작...")
    data = evaluate_signal()
    print(f">>> 점수: {data['score']} / 10.0 | 신호: {data['signal']['stage']}")
    send_discord_notification(data)


if __name__ == "__main__":
    main()