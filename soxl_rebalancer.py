import numpy as np
import json
import os
import requests
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

# ====================== 설정 ======================
load_dotenv()
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()

TICKER = "SOXL"
VOL_WINDOW = 20
STATE_FILE = "state.json"

# 실행 요일 (0=월, 1=화, 2=수, 3=목, 4=금)
# 금요일만 실행하는 것을 권장
ALLOWED_WEEKDAYS = [4]

MIN_WEIGHT_CHANGE = 0.08          # 8%p 이상 차이날 때만 리밸런싱

# 자동 비중 업데이트 여부 (True로 하면 리밸런싱 필요 시 비중을 자동 반영)
# GitHub Actions에서는 환경변수로도 제어 가능
AUTO_UPDATE_WEIGHT = os.getenv("AUTO_UPDATE_WEIGHT", "false").lower() == "true"

# 히스테리시스 적용 계단식 구간
BANDS_UP = [
    (0.00, 0.50, 0.65),
    (0.50, 0.72, 0.50),
    (0.72, 0.92, 0.35),
    (0.92, 10.0, 0.20),
]

BANDS_DOWN = [
    (0.00, 0.48, 0.65),
    (0.48, 0.68, 0.50),
    (0.68, 0.88, 0.35),
    (0.88, 10.0, 0.20),
]
# ==================================================


def load_state() -> dict:
    if Path(STATE_FILE).exists():
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "previous_vol": 0.60,
        "current_soxl_weight": 0.50,
        "last_run": None
    }


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def get_realized_volatility(ticker: str, window: int = 20) -> float:
    end = datetime.today()
    start = end - timedelta(days=window * 3)
    
    df = yf.download(ticker, start=start, end=end, progress=False)  # type: ignore[no-untyped-call]
    
    if df.empty:
        raise ValueError(f"{ticker} 데이터를 가져오지 못했습니다.")
    
    df["log_ret"] = np.log(df["Close"] / df["Close"].shift(1))
    recent_vol = df["log_ret"].tail(window).std() * np.sqrt(252)
    return float(recent_vol)


def get_target_weight(vol: float, previous_vol: float) -> float:
    bands = BANDS_UP if vol >= previous_vol else BANDS_DOWN
    for low, high, weight in bands:
        if low <= vol < high:
            return weight
    return 0.20


def should_rebalance(current: float, target: float, min_change: float) -> bool:
    return abs(current - target) >= min_change


def send_discord_notification(webhook_url: str, content: str):
    if not webhook_url:
        print("Discord Webhook URL이 없습니다.")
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
    print(f"자동 비중 업데이트: {'ON' if AUTO_UPDATE_WEIGHT else 'OFF'}")
    print("=" * 60)
    
    # 요일 체크
    if weekday not in ALLOWED_WEEKDAYS:
        print(f"오늘은 실행 요일이 아닙니다. (현재 요일: {weekday})")
        return
    
    # 상태 로드
    state = load_state()
    previous_vol = state["previous_vol"]
    current_weight = state["current_soxl_weight"]
    
    # 변동성 계산
    try:
        current_vol = get_realized_volatility(TICKER, VOL_WINDOW)
    except Exception as e:
        error_msg = f"❌ 변동성 계산 실패\n{e}"
        print(error_msg)
        send_discord_notification(os.getenv("DISCORD_WEBHOOK"), error_msg)
        return
    
    # 목표 비중 계산
    target_weight = get_target_weight(current_vol, previous_vol)
    need_rebalance = should_rebalance(current_weight, target_weight, MIN_WEIGHT_CHANGE)
    
    # 메시지 작성
    lines = [
        f"**SOXL + Cash 리밸런싱 리포트**",
        f"날짜: {today.strftime('%Y-%m-%d')} (금요일 종가 기준)",
        f"",
        f"• 최근 {VOL_WINDOW}일 실현 변동성: **{current_vol:.1%}**",
        f"• 이전 변동성: {previous_vol:.1%}",
        f"• 현재 SOXL 비중: **{current_weight:.0%}**",
        f"• 제안 SOXL 비중: **{target_weight:.0%}** (현금 {1 - target_weight:.0%})",
        f"",
    ]
    
    if need_rebalance:
        lines.append(f"✅ **리밸런싱 필요** (차이: {abs(current_weight - target_weight):.1%})")
        
        if AUTO_UPDATE_WEIGHT:
            lines.append(f"→ 비중을 자동으로 **{target_weight:.0%}**로 업데이트했습니다.")
            state["current_soxl_weight"] = target_weight
        else:
            lines.append(f"→ SOXL 비중을 **{target_weight:.0%}**로 수동 조정하세요.")
            lines.append(f"(자동 업데이트가 OFF 상태입니다)")
    else:
        lines.append(f"⏸️ 리밸런싱 불필요 (차이: {abs(current_weight - target_weight):.1%} < {MIN_WEIGHT_CHANGE:.0%})")
        lines.append("→ 현재 비중 유지")
    
    message = "\n".join(lines)
    print(message)
    
    # Discord 알림
    send_discord_notification(os.getenv("DISCORD_WEBHOOK"), message)
    
    # 상태 저장 (변동성은 항상 업데이트)
    state["previous_vol"] = current_vol
    state["last_run"] = today.isoformat()
    save_state(state)
    
    print("\n상태 저장 완료.")