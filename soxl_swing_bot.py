"""SOXL 3분할 스윙 봇 (단일 파일).

구성:
  1) 전략 로직 — 설정/상태/지표/점수/주문 결정/체결 (I/O 없음)
  2) 실전 알림 — 데이터 수집, 수동 상태 입력, 디스코드 전송

흐름:  compute_signals() → decide() → apply_order()
  - decide():      오늘 종가 기준으로 "무엇을 할지"만 결정 (상태 변경 없음)
  - apply_order(): 체결가를 받아 상태를 갱신하고 체결 결과(Fill)를 반환

실행:   python soxl_swing_bot.py      (미국 장 마감 후 실행)
백테스트: python soxl_swing_backtest.py  (이 파일의 전략 로직을 import해서 사용)
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf


# ===========================================================================
# 1. 전략 로직
# ===========================================================================
# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Config:
    total_budget: float = 1000.0
    # 매수 단계별 손절 비율 (1차, 2차, 3차)
    stop_loss_pct: tuple = (0.20, 0.15, 0.12)
    # 3분할 매수 비중 (총 예산 대비)
    buy_weights: tuple = (0.30, 0.35, 0.35)
    # 3분할 매도 비중
    trend_sell_weights: tuple = (0.25, 0.35, 0.40)
    range_sell_weights: tuple = (0.40, 0.35, 0.25)
    # "initial":   매도 시작 시점 보유량 기준 + 마지막 차수 전량 청산 (수정판)
    # "remaining": 매 차수 잔여 수량 기준 (원본 코드 동작, 약 29% 잔류 버그)
    sell_basis: str = "initial"
    buy_threshold: int = 65
    sell_threshold: int = 60
    fractional: bool = True  # False면 정수 주식만 거래

    # 지표 파라미터
    boll_period: int = 20
    boll_std: float = 2.0
    boll_ddof: int = 0  # 0: 모집단 표준편차(HTS 방식), 1: 표본표준편차(pandas 기본)
    ma_trend: int = 50
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    kdj_n: int = 9
    kdj_m1: int = 3
    kdj_m2: int = 3


# ---------------------------------------------------------------------------
# 상태 / 주문 / 체결
# ---------------------------------------------------------------------------
@dataclass
class PositionState:
    shares: float = 0.0
    avg_entry: float = 0.0
    buy_stage: int = 0  # 0 ~ 3
    sell_stage: int = 0  # 0 ~ 3
    sell_base_shares: float = 0.0  # 매도 사이클 시작 시점 보유 수량
    last_signal_date: str = ""  # 같은 날 중복 매수/매도 방지

    def reset(self) -> None:
        self.shares = 0.0
        self.avg_entry = 0.0
        self.buy_stage = 0
        self.sell_stage = 0
        self.sell_base_shares = 0.0


@dataclass(frozen=True)
class Order:
    kind: str  # "BUY" | "SELL" | "STOP_LOSS"
    signal_date: str
    uptrend: bool = False


@dataclass(frozen=True)
class Fill:
    kind: str  # "BUY" | "SELL" | "STOP_LOSS"
    stage: int  # 체결 후 차수 (STOP_LOSS는 0)
    shares: float
    price: float
    cash_flow: float  # 매수 음수, 매도/손절 양수
    label: str  # 예: "BUY_1/3", "SELL_2/3", "STOP_LOSS"


# ---------------------------------------------------------------------------
# 단계 헬퍼
# ---------------------------------------------------------------------------
def stage_stop_pct(cfg: Config, buy_stage: int) -> float:
    if buy_stage <= 0:
        return cfg.stop_loss_pct[0]
    return cfg.stop_loss_pct[min(buy_stage, len(cfg.stop_loss_pct)) - 1]


def stop_price(cfg: Config, state: PositionState) -> float:
    if state.shares <= 0 or state.avg_entry <= 0:
        return 0.0
    return round(state.avg_entry * (1.0 - stage_stop_pct(cfg, state.buy_stage)), 4)


def cum_buy_pct(cfg: Config, buy_stage: int) -> float:
    n = max(0, min(buy_stage, len(cfg.buy_weights)))
    return sum(cfg.buy_weights[:n]) * 100.0


def budget_pct(cfg: Config, shares: float, price: float) -> float:
    if cfg.total_budget <= 0 or shares <= 0:
        return 0.0
    return shares * price / cfg.total_budget * 100.0


def sell_weights(cfg: Config, uptrend: bool) -> tuple:
    return cfg.trend_sell_weights if uptrend else cfg.range_sell_weights


def planned_sell_shares(cfg: Config, state: PositionState, uptrend: bool) -> float:
    """다음 매도 차수에서 팔 수량 (apply_order와 알림 미리보기가 공유)."""
    weights = sell_weights(cfg, uptrend)
    idx = state.sell_stage
    last = idx >= len(weights) - 1

    if cfg.sell_basis == "initial":
        base = state.shares if idx == 0 else state.sell_base_shares
        if last:
            return state.shares  # 마지막 차수는 잔량 전량
        qty = min(state.shares, base * weights[idx])
    else:  # remaining (원본 동작)
        qty = state.shares * weights[idx]

    if not cfg.fractional:
        qty = min(state.shares, max(1.0, math.floor(qty)))
    return qty


# ---------------------------------------------------------------------------
# 지표 & 점수
# ---------------------------------------------------------------------------
def add_indicators(df: pd.DataFrame, cfg: Config = Config()) -> pd.DataFrame:
    d = df.copy()
    close = d["Close"]

    # 볼린저 밴드 & 추세 이평선
    d["boll_mid"] = close.rolling(cfg.boll_period).mean()
    std = close.rolling(cfg.boll_period).std(ddof=cfg.boll_ddof)
    d["boll_upper"] = d["boll_mid"] + cfg.boll_std * std
    d["boll_lower"] = d["boll_mid"] - cfg.boll_std * std
    d["ma_trend"] = close.rolling(cfg.ma_trend).mean()

    # 추세 필터: 종가 > 20일선 & 20일선/50일선 상향 기울기
    d["is_uptrend"] = (
        (close > d["boll_mid"])
        & (d["boll_mid"] > d["boll_mid"].shift(3))
        & (d["ma_trend"] >= d["ma_trend"].shift(3))
    )

    # MACD
    ema_fast = close.ewm(span=cfg.macd_fast, adjust=False).mean()
    ema_slow = close.ewm(span=cfg.macd_slow, adjust=False).mean()
    d["macd"] = ema_fast - ema_slow
    d["macd_signal"] = d["macd"].ewm(span=cfg.macd_signal, adjust=False).mean()
    d["macd_hist"] = d["macd"] - d["macd_signal"]

    # KDJ (K/D 시드 50)
    low_n = d["Low"].rolling(cfg.kdj_n).min()
    high_n = d["High"].rolling(cfg.kdj_n).max()
    rsv = ((close - low_n) / (high_n - low_n).replace(0, np.nan) * 100).fillna(50).to_numpy()

    k_arr = np.empty(len(rsv))
    d_arr = np.empty(len(rsv))
    k_prev = d_prev = 50.0
    for i, v in enumerate(rsv):
        k_prev = ((cfg.kdj_m1 - 1) * k_prev + v) / cfg.kdj_m1
        d_prev = ((cfg.kdj_m2 - 1) * d_prev + k_prev) / cfg.kdj_m2
        k_arr[i], d_arr[i] = k_prev, d_prev
    d["kdj_k"] = k_arr
    d["kdj_d"] = d_arr
    d["kdj_j"] = 3 * d["kdj_k"] - 2 * d["kdj_d"]

    # 직전 5일 저점 지지선 (당일 제외)
    d["support_5d"] = d["Low"].rolling(5).min().shift(1)
    return d


def add_scores(d: pd.DataFrame, cfg: Config = Config()) -> pd.DataFrame:
    d = d.copy()

    # 매수 점수 (100점 만점)
    boll_buy = (d["Close"] <= d["boll_lower"] * 1.05).astype(int) * 35
    macd_gc = (d["macd"] > d["macd_signal"]) & (d["macd"].shift(1) <= d["macd_signal"].shift(1))
    macd_buy = (macd_gc & (d["macd_hist"] > d["macd_hist"].shift(1))).astype(int) * 35
    kdj_gc = (d["kdj_k"] > d["kdj_d"]) & (d["kdj_k"].shift(1) <= d["kdj_d"].shift(1))
    kdj_buy = (kdj_gc & (d["kdj_k"] < 55) & (d["Close"] >= d["support_5d"])).astype(int) * 30
    d["buy_score"] = boll_buy + macd_buy + kdj_buy
    d["buy_signal"] = d["buy_score"] >= cfg.buy_threshold

    # 매도 점수 (100점 만점)
    kdj_dc = (d["kdj_k"] < d["kdj_d"]) & (d["kdj_k"].shift(1) >= d["kdj_d"].shift(1))
    overbought = (d["kdj_k"] > 75) | (d["kdj_j"] > 90)
    kdj_sell = (overbought & kdj_dc).astype(int) * 45

    macd_weak = (d["macd_hist"] < d["macd_hist"].shift(1)) & (
        d["macd_hist"].shift(1) < d["macd_hist"].shift(2)
    )
    mom_k = np.where(d["is_uptrend"], 68.0, 58.0)
    macd_sell = (macd_weak & (d["kdj_k"] > mom_k)).astype(int) * 35
    upper_sell = (d["Close"] >= d["boll_upper"] * 0.98).astype(int) * 20

    d["sell_score"] = kdj_sell + macd_sell + upper_sell
    d["sell_signal"] = d["sell_score"] >= cfg.sell_threshold
    return d


def compute_signals(df: pd.DataFrame, cfg: Config = Config()) -> pd.DataFrame:
    return add_scores(add_indicators(df, cfg), cfg)


# ---------------------------------------------------------------------------
# 의사결정 / 체결
# ---------------------------------------------------------------------------
def decide(cfg: Config, state: PositionState, row, date_str: str) -> Order | None:
    """종가 기준 신호로 주문을 결정한다. state는 변경하지 않는다."""
    price = float(row["Close"])
    uptrend = bool(row["is_uptrend"])

    # 1) 손절 (최우선, 같은 날 중복 방지 대상 아님)
    sp = stop_price(cfg, state)
    if sp > 0 and price < sp:
        return Order("STOP_LOSS", date_str, uptrend)

    if state.last_signal_date == date_str:
        return None

    # 2) 분할 매수
    if bool(row["buy_signal"]) and state.buy_stage < len(cfg.buy_weights):
        return Order("BUY", date_str, uptrend)

    # 3) 분할 매도
    if (
        bool(row["sell_signal"])
        and state.shares > 0
        and state.sell_stage < len(cfg.range_sell_weights)
    ):
        return Order("SELL", date_str, uptrend)

    return None


def apply_order(
    cfg: Config,
    state: PositionState,
    order: Order,
    price: float,
    max_cash: float | None = None,
) -> Fill | None:
    """체결가로 상태를 갱신한다. 체결 불가(현금 부족 등)면 None."""
    if order.kind == "STOP_LOSS":
        qty = state.shares
        state.reset()
        state.last_signal_date = order.signal_date
        return Fill("STOP_LOSS", 0, qty, price, qty * price, "STOP_LOSS")

    if order.kind == "BUY":
        alloc = cfg.total_budget * cfg.buy_weights[state.buy_stage]
        if max_cash is not None:
            alloc = min(alloc, max_cash)
        qty = alloc / price
        if not cfg.fractional:
            qty = math.floor(qty)
        if qty <= 0:
            return None

        new_total = state.shares + qty
        state.avg_entry = (state.avg_entry * state.shares + price * qty) / new_total
        state.shares = new_total
        state.buy_stage += 1
        state.sell_stage = 0
        state.sell_base_shares = 0.0
        state.last_signal_date = order.signal_date
        return Fill("BUY", state.buy_stage, qty, price, -qty * price, f"BUY_{state.buy_stage}/3")

    if order.kind == "SELL":
        if state.sell_stage == 0:
            state.sell_base_shares = state.shares
        qty = planned_sell_shares(cfg, state, order.uptrend)
        state.shares -= qty
        state.sell_stage += 1
        stage = state.sell_stage
        state.last_signal_date = order.signal_date
        if state.shares <= 1e-6:
            state.reset()
            state.last_signal_date = order.signal_date
        return Fill("SELL", stage, qty, price, qty * price, f"SELL_{stage}/3")

    raise ValueError(f"unknown order kind: {order.kind}")


# ===========================================================================
# 2. 실전 알림
# ===========================================================================
TICKER = "SOXL"
CFG = Config(total_budget=1000.0)

# ---------------------------------------------------------------------------
# [수동 상태] 체결 후 직접 수정하는 값
#   sell_base_shares: 매도를 이미 시작했다면(sell_stage >= 1) 첫 매도 직전 보유 수량.
#                     매도 전(sell_stage = 0)이면 0으로 두면 된다.
# ---------------------------------------------------------------------------
INITIAL_STATE = PositionState(
    shares=0.0,
    avg_entry=0.0,
    buy_stage=0,
    sell_stage=0,
    sell_base_shares=0.0,
)

COLORS = {
    "BUY_1/3": 0x2ECC71, "BUY_2/3": 0x27AE60, "BUY_3/3": 0x1E8449,
    "SELL_1/3": 0xF39C12, "SELL_2/3": 0xE67E22, "SELL_3/3": 0xD35400,
    "STOP_LOSS": 0xE74C3C, "HOLD": 0x95A5A6,
}


# ---------------------------------------------------------------------------
# 설정 / 데이터
# ---------------------------------------------------------------------------
def load_discord_webhook() -> str:
    val = os.getenv("DISCORD_WEBHOOK", "").strip()
    if val:
        return val
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, v = line.split("=", 1)
                    if key.strip() == "DISCORD_WEBHOOK":
                        return v.strip().strip('"').strip("'")
    return ""


def fetch_daily(ticker: str) -> pd.DataFrame | None:
    raw = yf.download(ticker, period="1y", interval="1d", auto_adjust=True, progress=False)
    if raw is None or raw.empty:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)
    raw.index = pd.to_datetime(raw.index).tz_localize(None)
    return drop_incomplete_bar(raw)


def drop_incomplete_bar(df: pd.DataFrame) -> pd.DataFrame:
    """장중에 실행했다면 아직 마감되지 않은 마지막 일봉을 제거한다."""
    now = datetime.now(ZoneInfo("America/New_York"))
    if df.index[-1].date() == now.date() and now.hour < 16:
        return df.iloc[:-1]
    return df


# ---------------------------------------------------------------------------
# 알림 메시지
# ---------------------------------------------------------------------------
def next_plan_lines(cfg: Config, state: PositionState, price: float, uptrend: bool) -> tuple[str, str]:
    if state.buy_stage < len(cfg.buy_weights) and price > 0:
        stage = state.buy_stage + 1
        weight = cfg.buy_weights[state.buy_stage]
        cash = cfg.total_budget * weight
        add = cash / price
        prev_avg = state.avg_entry if state.shares > 0 else price
        est_avg = (prev_avg * state.shares + price * add) / (state.shares + add)
        est_stop = round(est_avg * (1 - stage_stop_pct(cfg, stage)), 2)
        buy_line = (f"🟢 **다음 매수({stage}/3차)**: 총예산 **{weight*100:.0f}%**(${cash:,.0f}) → "
                    f"예상 평단 **${est_avg:.2f}** / 손절(-{stage_stop_pct(cfg, stage)*100:.0f}%) **${est_stop:.2f}**")
    else:
        buy_line = "🟢 **다음 매수**: **완료(3/3차 진입)**"

    n_sell = len(cfg.range_sell_weights)
    if state.shares > 0 and state.sell_stage < n_sell:
        stage = state.sell_stage + 1
        qty = planned_sell_shares(cfg, state, uptrend)
        base = state.shares if state.sell_stage == 0 else state.sell_base_shares
        sell_line = (f"🔴 **다음 매도({stage}/3차)**: **{qty:.4f}주**(시작 보유 {base:.4f}주의 "
                     f"{qty/base*100:.0f}%) → 총예산 약 **{budget_pct(cfg, qty, price):.1f}%**")
    elif state.shares > 0:
        sell_line = "🔴 **다음 매도**: **완료(3/3차 축소)**"
    else:
        sell_line = "🔴 **다음 매도**: **미보유(포지션 없음)**"
    return buy_line, sell_line


def build_embed(cfg: Config, ticker: str, row: pd.Series, date_str: str,
                label: str, detail: str, state: PositionState) -> dict:
    price = float(row["Close"])
    uptrend = bool(row["is_uptrend"])
    buy_line, sell_line = next_plan_lines(cfg, state, price, uptrend)
    sp = stop_price(cfg, state)
    return {
        "title": f"[{ticker}] {label} | 📌 종가 ${price:.2f}",
        "description": (f"📅 **기준일**: {date_str} | 🌊 **국면**: {'상승 추세장' if uptrend else '비추세/조정장'}\n"
                        f"💡 **상태**: {detail}"),
        "color": COLORS.get(label, 0x95A5A6),
        "fields": [
            {
                "name": "📊 점수 & 현재 단계 (총예산 기준 %)",
                "value": (
                    f"🎯 **매수/매도 점수**: **{int(row['buy_score'])}점** / **{int(row['sell_score'])}점**\n"
                    f"📦 **현재 매수/매도**: **{state.buy_stage}/3**(누적 **{cum_buy_pct(cfg, state.buy_stage):.0f}%**) / "
                    f"**{state.sell_stage}/3**(보유 총예산 **{budget_pct(cfg, state.shares, price):.1f}%**)\n"
                    f"{buy_line}\n{sell_line}"
                ),
                "inline": False,
            },
            {
                "name": "💼 포지션 & 기술 지표",
                "value": (
                    f"💰 **보유 수량**: **{state.shares:.4f}주** (평단 **${state.avg_entry:.2f}**, "
                    f"손절 -{stage_stop_pct(cfg, state.buy_stage)*100:.0f}% **${sp:.2f}**)\n"
                    f"🛡️ **5일 지지선**: **${float(row['support_5d']):.2f}** | "
                    f"📉 **BOLL 하단**: **${float(row['boll_lower']):.2f}**\n"
                    f"📈 **MACD Hist**: **{float(row['macd_hist']):.3f}** | "
                    f"📊 **K/D/J**: **{float(row['kdj_k']):.1f}** / **{float(row['kdj_d']):.1f}** / **{float(row['kdj_j']):.1f}**"
                ),
                "inline": False,
            },
        ],
    }


def send_discord(webhook: str, embed: dict) -> None:
    if not webhook:
        print("[알림 경고] DISCORD_WEBHOOK 환경변수 또는 .env 값이 설정되지 않았습니다.")
        return
    try:
        res = requests.post(webhook, json={"username": "SOXL 3-Split Bot", "embeds": [embed]}, timeout=10)
    except requests.RequestException as e:
        print(f"디스코드 전송 오류: {e}")
        return
    print("디스코드 알림 전송 성공" if res.status_code in (200, 204)
          else f"디스코드 전송 실패 ({res.status_code}): {res.text}")


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
def describe_fill(cfg: Config, label: str, fill, state: PositionState, before: PositionState) -> str:
    if fill.kind == "STOP_LOSS":
        return (f"손절가(${stop_price(cfg, before):.2f}) 이탈 → {fill.shares:.4f}주 전량 청산 "
                f"(평단 ${before.avg_entry:.2f} → ${fill.price:.2f})")
    if fill.kind == "BUY":
        return (f"{fill.stage}차 매수: +{fill.shares:.4f}주(${-fill.cash_flow:,.0f}, 누적 "
                f"{cum_buy_pct(cfg, fill.stage):.0f}%) → 총 {state.shares:.4f}주, 평단 ${state.avg_entry:.2f}")
    return (f"{fill.stage}차 매도: {fill.shares:.4f}주 매도(총예산 약 {budget_pct(cfg, fill.shares, fill.price):.1f}%), "
            f"잔여 {state.shares:.4f}주")


def main() -> None:
    raw = fetch_daily(TICKER)
    if raw is None or raw.empty:
        print(f"[{TICKER}] 일봉 데이터를 불러오지 못했습니다.")
        return

    df = compute_signals(raw, CFG)
    latest = df.iloc[-1]
    need = ["boll_lower", "macd_hist", "kdj_k", "ma_trend", "support_5d"]
    if latest[need].isna().any():
        print(f"[{TICKER}] 지표 계산에 필요한 데이터가 부족합니다.")
        return
    date_str = df.index[-1].strftime("%Y-%m-%d")

    before = replace(INITIAL_STATE)
    state = replace(INITIAL_STATE)  # 알림용 시뮬레이션 상태 (원본 상태는 보존)
    order = decide(CFG, state, latest, date_str)

    if order is None:
        label, detail = "HOLD", "조건 미충족 — 관망 유지"
    else:
        fill = apply_order(CFG, state, order, float(latest["Close"]))
        if fill is None:
            label, detail = "HOLD", "주문 체결 불가(수량 0) — 관망"
        else:
            label, detail = fill.label, describe_fill(CFG, fill.label, fill, state, before)

    print(f"[{date_str}] {TICKER} -> {label}: {detail}")
    send_discord(load_discord_webhook(), build_embed(CFG, TICKER, latest, date_str, label, detail, state))


if __name__ == "__main__":
    main()