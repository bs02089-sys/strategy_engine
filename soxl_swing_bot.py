"""SOXL 3분할 스윙 전략 — 순수 로직 모듈 (네트워크/파일 I/O 없음).

백테스트(backtest.py)와 실전 알림(soxl_alert.py)이 이 모듈을 공유한다.

흐름:  compute_signals() → decide() → apply_order()
  - decide():      오늘 종가 기준으로 "무엇을 할지"만 결정 (상태 변경 없음)
  - apply_order(): 체결가를 받아 상태를 갱신하고 체결 결과(Fill)를 반환
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd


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