import json
import os
import numpy as np
import pandas as pd
import requests
import yfinance as yf


def load_discord_webhook() -> str:
    env_val = os.getenv("DISCORD_WEBHOOK", "").strip()
    if env_val:
        return env_val

    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip() == "DISCORD_WEBHOOK":
                    return val.strip().strip('"').strip("'")
    return ""


DISCORD_WEBHOOK = load_discord_webhook()

# 총 매수 예산 (USD) — 알림의 총 예산 대비 % 계산 기준
TOTAL_BUDGET = 10000.0

# 매수 단계별 손절 비율 (1차: -20%, 2차: -15%, 3차: -12%)
STAGE_STOP_LOSS_PCT = {
    1: 0.20,
    2: 0.15,
    3: 0.12,
}

# ---------------------------------------------------------
# [메모리 상태 설정] JSON 파일 없이 코드 내에서 직접 관리
# 매번 수정할 핵심 4개: shares, avg_entry, buy_stage, sell_stage
# ---------------------------------------------------------
POSITION_STATE = {
    "shares": 0.0,         # 현재 보유 수량
    "avg_entry": 0.0,      # 평균 매수가
    "buy_stage": 0,        # 매수 단계 (0 ~ 3)
    "sell_stage": 0,       # 매도 단계 (0 ~ 3)
    "stop_price": 0.0,     # 손절 기준가 (단계별 손절폭으로 자동 계산)
    "last_action_date": "",
}

# 3분할 매수 비중 (총 예산의 30% / 35% / 35% -> 누적 30% / 65% / 100%)
BUY_SPLIT_WEIGHTS = [0.30, 0.35, 0.35]

# 3분할 매도 비중 (보유 수량 기준 축소 비율)
TREND_SELL_SPLIT_WEIGHTS = [0.25, 0.35, 0.40]
RANGE_SELL_SPLIT_WEIGHTS = [0.40, 0.35, 0.25]


def get_stage_stop_pct(buy_stage: int) -> float:
    if buy_stage <= 0:
        return STAGE_STOP_LOSS_PCT[1]
    clamped = min(buy_stage, max(STAGE_STOP_LOSS_PCT.keys()))
    return STAGE_STOP_LOSS_PCT.get(clamped, STAGE_STOP_LOSS_PCT[1])


def get_stage_stop_price(avg_entry: float, buy_stage: int) -> float:
    if avg_entry <= 0:
        return 0.0
    stop_pct = get_stage_stop_pct(buy_stage)
    return round(avg_entry * (1.0 - stop_pct), 4)


def get_buy_stage_budget_pct(buy_stage: int) -> float:
    clamped = max(0, min(buy_stage, len(BUY_SPLIT_WEIGHTS)))
    return sum(BUY_SPLIT_WEIGHTS[:clamped]) * 100.0


def get_position_budget_pct(shares: float, price: float, total_budget: float) -> float:
    if total_budget <= 0 or shares <= 0:
        return 0.0
    return ((shares * price) / total_budget) * 100.0


def add_indicators(
    df: pd.DataFrame,
    boll_period: int = 20,
    boll_std: float = 2.0,
    ma_trend: int = 50,
    macd_fast: int = 12,
    macd_slow: int = 26,
    macd_signal: int = 9,
    kdj_n: int = 9,
    kdj_m1: int = 3,
    kdj_m2: int = 3,
) -> pd.DataFrame:
    data = df.copy()

    # 볼린저 밴드 & 추세 이평선
    data["boll_mid"] = data["Close"].rolling(boll_period).mean()
    rolling_std = data["Close"].rolling(boll_period).std()
    data["boll_upper"] = data["boll_mid"] + boll_std * rolling_std
    data["boll_lower"] = data["boll_mid"] - boll_std * rolling_std
    data["ma_50"] = data["Close"].rolling(ma_trend).mean()

    # 추세 필터: 종가 > 20일선(볼린저 중심) & 20일선/50일선 상향 기울기
    data["is_uptrend"] = (
        (data["Close"] > data["boll_mid"])
        & (data["boll_mid"] > data["boll_mid"].shift(3))
        & (data["ma_50"] >= data["ma_50"].shift(3))
    )

    # MACD
    ema_fast = data["Close"].ewm(span=macd_fast, adjust=False).mean()
    ema_slow = data["Close"].ewm(span=macd_slow, adjust=False).mean()
    data["macd"] = ema_fast - ema_slow
    data["macd_signal"] = data["macd"].ewm(span=macd_signal, adjust=False).mean()
    data["macd_hist"] = data["macd"] - data["macd_signal"]

    # KDJ
    low_n = data["Low"].rolling(kdj_n).min()
    high_n = data["High"].rolling(kdj_n).max()
    rsv = ((data["Close"] - low_n) / (high_n - low_n).replace(0, np.nan)) * 100
    rsv = rsv.fillna(50)

    k_vals, d_vals = [], []
    k_prev, d_prev = 50.0, 50.0
    for val in rsv:
        k_curr = ((kdj_m1 - 1) * k_prev + val) / kdj_m1
        d_curr = ((kdj_m2 - 1) * d_prev + k_curr) / kdj_m2
        k_vals.append(k_curr)
        d_vals.append(d_curr)
        k_prev, d_prev = k_curr, d_curr

    data["kdj_k"] = k_vals
    data["kdj_d"] = d_vals
    data["kdj_j"] = 3 * data["kdj_k"] - 2 * data["kdj_d"]

    # 직전 5일 저점 지지선
    data["support_5d"] = data["Low"].rolling(5).min().shift(1)
    return data


def score_row(df: pd.DataFrame, buy_threshold: int = 65, sell_threshold: int = 60) -> pd.DataFrame:
    d = df.copy()

    # 매수 점수 (100점 만점)
    cond_boll_buy = (d["Close"] <= d["boll_lower"] * 1.05).astype(int) * 35
    macd_gc = (d["macd"] > d["macd_signal"]) & (d["macd"].shift(1) <= d["macd_signal"].shift(1))
    macd_hist_rising = d["macd_hist"] > d["macd_hist"].shift(1)
    cond_macd_buy = (macd_gc & macd_hist_rising).astype(int) * 35

    kdj_gc = (d["kdj_k"] > d["kdj_d"]) & (d["kdj_k"].shift(1) <= d["kdj_d"].shift(1))
    holds_support = d["Close"] >= d["support_5d"]
    cond_kdj_buy = (kdj_gc & (d["kdj_k"] < 55) & holds_support).astype(int) * 30

    d["buy_score"] = cond_boll_buy + cond_macd_buy + cond_kdj_buy
    d["buy_signal"] = d["buy_score"] >= buy_threshold

    # 매도 점수 (100점 만점)
    kdj_dc = (d["kdj_k"] < d["kdj_d"]) & (d["kdj_k"].shift(1) >= d["kdj_d"].shift(1))
    overbought = (d["kdj_k"] > 75) | (d["kdj_j"] > 90)
    cond_kdj_sell = (overbought & kdj_dc).astype(int) * 45

    macd_weakening = (d["macd_hist"] < d["macd_hist"].shift(1)) & (
        d["macd_hist"].shift(1) < d["macd_hist"].shift(2)
    )
    mom_k_threshold = np.where(d["is_uptrend"], 68.0, 58.0)
    cond_macd_sell = (macd_weakening & (d["kdj_k"] > mom_k_threshold)).astype(int) * 35

    near_upper_boll = (d["Close"] >= d["boll_upper"] * 0.98).astype(int) * 20

    d["sell_score"] = cond_kdj_sell + cond_macd_sell + near_upper_boll
    d["sell_signal"] = d["sell_score"] >= sell_threshold
    return d


def evaluate_action(row: pd.Series, date_str: str, state: dict, total_budget: float = TOTAL_BUDGET):
    price = float(row["Close"])
    is_uptrend = bool(row["is_uptrend"])
    buy_sig = bool(row["buy_signal"])
    sell_sig = bool(row["sell_signal"])

    # 보유 중이면 현재 매수 단계 기준 손절가 동기화
    if state["shares"] > 0 and state["avg_entry"] > 0:
        state["stop_price"] = get_stage_stop_price(state["avg_entry"], state["buy_stage"])

    action = "HOLD"
    detail = "조건 미충족 — 관망 유지"

    # 1. 단계별 손절가 이탈 손절 체크
    if state["shares"] > 0 and state["stop_price"] > 0:
        if price < state["stop_price"]:
            sold_shares = state["shares"]
            sold_budget_pct = get_position_budget_pct(sold_shares, price, total_budget)
            stop_pct_label = get_stage_stop_pct(state["buy_stage"]) * 100.0
            action = "STOP_LOSS"
            detail = (
                f"{state['buy_stage']}차 손절가(${state['stop_price']:.2f}, 평단 -{stop_pct_label:.0f}%) 이탈 → "
                f"잔여 {sold_shares:.4f}주(총예산 {sold_budget_pct:.1f}%) 전량 손절 "
                f"(평단 ${state['avg_entry']:.2f} → 청산가 ${price:.2f})"
            )
            state.update({
                "shares": 0.0,
                "avg_entry": 0.0,
                "buy_stage": 0,
                "sell_stage": 0,
                "stop_price": 0.0,
                "last_action_date": date_str,
            })
            return action, detail

    # 2. 3분할 매수
    if buy_sig and state["buy_stage"] < 3 and state["last_action_date"] != date_str:
        weight = BUY_SPLIT_WEIGHTS[state["buy_stage"]]
        step_budget_pct = weight * 100.0
        alloc_cash = total_budget * weight
        add_shares = alloc_cash / price

        prev_shares = state["shares"]
        new_shares = prev_shares + add_shares
        state["avg_entry"] = (
            (state["avg_entry"] * prev_shares + price * add_shares) / new_shares
            if new_shares > 0
            else price
        )
        state["shares"] = new_shares
        state["buy_stage"] += 1
        state["sell_stage"] = 0
        state["stop_price"] = get_stage_stop_price(state["avg_entry"], state["buy_stage"])
        state["last_action_date"] = date_str

        cum_budget_pct = get_buy_stage_budget_pct(state["buy_stage"])
        stop_pct_label = get_stage_stop_pct(state["buy_stage"]) * 100.0
        action = f"BUY_{state['buy_stage']}/3"
        detail = (
            f"{state['buy_stage']}차 매수: 총예산 {step_budget_pct:.0f}% 추가(${alloc_cash:.0f}, 누적 {cum_budget_pct:.0f}%) → "
            f"+{add_shares:.4f}주 (총 {new_shares:.4f}주, 평단 ${state['avg_entry']:.2f}, 손절선 - {stop_pct_label:.0f}% ${state['stop_price']:.2f})"
        )
        return action, detail

    # 3. 3분할 매도
    if sell_sig and state["shares"] > 0 and state["sell_stage"] < 3 and state["last_action_date"] != date_str:
        weights = TREND_SELL_SPLIT_WEIGHTS if is_uptrend else RANGE_SELL_SPLIT_WEIGHTS
        sell_ratio = weights[state["sell_stage"]]
        sell_shares = state["shares"] * sell_ratio
        sell_budget_pct = get_position_budget_pct(sell_shares, price, total_budget)

        state["shares"] -= sell_shares
        state["sell_stage"] += 1
        rem_budget_pct = get_position_budget_pct(state["shares"], price, total_budget)
        state["last_action_date"] = date_str

        regime_label = "추세장" if is_uptrend else "비추세장"
        action = f"SELL_{state['sell_stage']}/3"
        detail = (
            f"[{regime_label}] {state['sell_stage']}차 매도: 보유의 {sell_ratio*100:.0f}% 축소 "
            f"(총예산 약 {sell_budget_pct:.1f}% 매도, 잔여 총예산 약 {rem_budget_pct:.1f}%, 손절선 ${state['stop_price']:.2f})"
        )
        if state["shares"] <= 1e-6:
            state.update({
                "shares": 0.0,
                "avg_entry": 0.0,
                "buy_stage": 0,
                "sell_stage": 0,
                "stop_price": 0.0,
            })
        return action, detail

    return action, detail


def build_next_plan_lines(row: pd.Series, state: dict, total_budget: float = TOTAL_BUDGET):
    price = float(row["Close"])
    is_uptrend = bool(row["is_uptrend"])

    # 다음 매수 계획 및 현재가 기준 예상 평단/단계별 손절가
    if state["buy_stage"] < 3 and price > 0:
        next_buy_stage = state["buy_stage"] + 1
        next_buy_weight = BUY_SPLIT_WEIGHTS[state["buy_stage"]]
        next_buy_pct = next_buy_weight * 100.0
        next_buy_cash = total_budget * next_buy_weight
        add_shares = next_buy_cash / price

        prev_shares = state["shares"]
        prev_avg = state["avg_entry"] if prev_shares > 0 else price
        est_avg = (prev_avg * prev_shares + price * add_shares) / (prev_shares + add_shares)
        next_stop_pct = get_stage_stop_pct(next_buy_stage) * 100.0
        est_stop = get_stage_stop_price(est_avg, next_buy_stage)

        next_buy_line = (
            f"🟢 **다음 매수({next_buy_stage}/3차)**: 총예산 **{next_buy_pct:.0f}%**(${next_buy_cash:,.0f}) → "
            f"예상 평단 **${est_avg:.2f}** / 손절(-{next_stop_pct:.0f}%) **${est_stop:.2f}**"
        )
    else:
        next_buy_line = "🟢 **다음 매수**: **완료(3/3차 진입)**"

    # 다음 매도 계획 (현재 보유 수량 기준)
    pos_budget_pct = get_position_budget_pct(state["shares"], price, total_budget)
    if state["shares"] > 0 and state["sell_stage"] < 3:
        next_sell_stage = state["sell_stage"] + 1
        sell_weights = TREND_SELL_SPLIT_WEIGHTS if is_uptrend else RANGE_SELL_SPLIT_WEIGHTS
        next_sell_share_pct = sell_weights[state["sell_stage"]] * 100.0
        next_sell_budget_pct = pos_budget_pct * (next_sell_share_pct / 100.0)
        next_sell_cash = total_budget * (next_sell_budget_pct / 100.0)

        next_sell_line = (
            f"🔴 **다음 매도({next_sell_stage}/3차)**: 보유 **{next_sell_share_pct:.0f}%** 축소 → "
            f"총예산 약 **{next_sell_budget_pct:.1f}%**(${next_sell_cash:,.0f} 규모)"
        )
    elif state["shares"] > 0:
        next_sell_line = "🔴 **다음 매도**: **완료(3/3차 축소)**"
    else:
        next_sell_line = "🔴 **다음 매도**: **미보유(포지션 없음)**"

    return next_buy_line, next_sell_line


def send_discord_alert(webhook: str, ticker: str, row: pd.Series, date_str: str, action: str, detail: str, state: dict, total_budget: float = TOTAL_BUDGET):
    if not webhook:
        print("[알림 경고] DISCORD_WEBHOOK 환경변수 또는 .env 값이 설정되지 않았습니다.")
        return

    price = float(row["Close"])
    buy_cum_pct = get_buy_stage_budget_pct(state["buy_stage"])
    pos_budget_pct = get_position_budget_pct(state["shares"], price, total_budget)
    stop_pct_label = get_stage_stop_pct(state["buy_stage"]) * 100.0
    display_stop = (
        get_stage_stop_price(state["avg_entry"], state["buy_stage"])
        if state["shares"] > 0 and state["avg_entry"] > 0
        else state["stop_price"]
    )
    next_buy_line, next_sell_line = build_next_plan_lines(row, state, total_budget)

    color_map = {
        "BUY_1/3": 0x2ECC71,
        "BUY_2/3": 0x27AE60,
        "BUY_3/3": 0x1E8449,
        "SELL_1/3": 0xF39C12,
        "SELL_2/3": 0xE67E22,
        "SELL_3/3": 0xD35400,
        "STOP_LOSS": 0xE74C3C,
        "HOLD": 0x95A5A6,
    }
    color = color_map.get(action, 0x95A5A6)
    regime = "상승 추세장" if bool(row["is_uptrend"]) else "비추세/조정장"

    embed = {
        "title": f"[{ticker}] {action} | 📌 **종가 ${price:.2f}**",
        "description": f"📅 **기준일**: {date_str} | 🌊 **국면**: {regime}\n💡 **상태**: {detail}",
        "color": color,
        "fields": [
            {
                "name": "📊 점수 & 현재 단계 (총예산 기준 %)",
                "value": (
                    f"🎯 **매수/매도 점수**: **{int(row['buy_score'])}점** / **{int(row['sell_score'])}점**\n"
                    f"📦 **현재 매수/매도**: **{state['buy_stage']}/3**(누적 **{buy_cum_pct:.0f}%**) / **{state['sell_stage']}/3**(보유 총예산 **{pos_budget_pct:.1f}%**)\n"
                    f"{next_buy_line}\n"
                    f"{next_sell_line}"
                ),
                "inline": False,
            },
            {
                "name": "💼 포지션 & 기술 지표",
                "value": (
                    f"💰 **보유 수량**: **{state['shares']:.4f}주** (평단 **${state['avg_entry']:.2f}**, 손절 -{stop_pct_label:.0f}% **${display_stop:.2f}**)\n"
                    f"🛡️ **5일 지지선**: **${float(row['support_5d']):.2f}** | 📉 **BOLL 하단**: **${float(row['boll_lower']):.2f}**\n"
                    f"📈 **MACD Hist**: **{float(row['macd_hist']):.3f}** | 📊 **K/D/J**: **{float(row['kdj_k']):.1f}** / **{float(row['kdj_d']):.1f}** / **{float(row['kdj_j']):.1f}**"
                ),
                "inline": False,
            },
        ],
    }

    res = requests.post(
        webhook,
        data=json.dumps({"username": "SOXL 3-Split Bot", "embeds": [embed]}),
        headers={"Content-Type": "application/json"},
        timeout=10,
    )
    if res.status_code == 204:
        print("디스코드 알림 전송 성공")
    else:
        print(f"디스코드 전송 실패 ({res.status_code}): {res.text}")


def main():
    ticker = "SOXL"
    raw = yf.download(ticker, period="6mo", interval="1d", auto_adjust=True, progress=False)
    if raw is None or raw.empty:
        print(f"[{ticker}] 일봉 데이터를 불러오지 못했습니다.")
        return

    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)

    df = add_indicators(raw)
    df = score_row(df, buy_threshold=65, sell_threshold=60)

    if df.empty:
        print(f"[{ticker}] 지표 계산 후 유효한 데이터가 없습니다.")
        return

    latest = df.iloc[-1]
    date_str = df.index[-1].strftime("%Y-%m-%d")

    action, detail = evaluate_action(latest, date_str, POSITION_STATE, total_budget=TOTAL_BUDGET)
    print(f"[{date_str}] {ticker} -> {action}: {detail}")
    send_discord_alert(DISCORD_WEBHOOK, ticker, latest, date_str, action, detail, POSITION_STATE, total_budget=TOTAL_BUDGET)


if __name__ == "__main__":
    main()