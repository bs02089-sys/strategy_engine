"""SOXL/다중 종목 코어 포지션(ATR) 공통 규칙.

실전 주문 계획(soxl_core_atr.py), 알림기(soxl_atr_loc_notifier.py),
백테스트(soxl_core_atr_backtest.py)가 동일한 다중 종목 핵심 계산 함수를 사용한다.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

try:
    from dotenv import load_dotenv as _external_load_dotenv
except ImportError:
    _external_load_dotenv = None

STATE_FILE_PATH = Path("portfolio_state.json")
ENV_FILE_PATH = Path(".env")
DEFAULT_ATR_PERIOD = 14

# 전략 카드 규칙
HEALTH_FULL_BUY = 0.35              # Buy factor BM = min(1, H ÷ 35%)
HEALTH_INCOME_MIN = 0.50            # 건강도 50% 미만이면 수입(income) 없음
INCOME_RATE = 0.50                  # income = 매도대금 × 50% × H
DEFAULT_MILESTONE_MULTIPLE = 2.0    # 기준선 대비 주식 평가액 마일스톤 배수 기본값
DEFAULT_HIGH_LOOKBACK_DAYS = 252    # 고점 되돌림 인출 신호용 최근 고점 기간(거래일)

FILL_LABELS = {"loc": "LOC", "limit": "지정가"}


@dataclass(frozen=True)
class BandProfile:
    mode: str = "symmetric"  # "symmetric" | "asymmetric_clamped"
    clamp_low: float = 0.5
    clamp_high: float = 1.8


DEFAULT_BAND_PROFILES: dict[str, BandProfile] = {
    "SOXL": BandProfile(
        mode="asymmetric_clamped",
        clamp_low=0.5,
        clamp_high=1.8,
    ),
    "TQQQ": BandProfile(
        mode="symmetric",
        clamp_low=0.5,
        clamp_high=1.8,
    ),
}


@dataclass
class TickerEntry:
    ticker: str
    state: dict[str, Any]
    cfg: dict[str, Any]


# ─────────────────────────────────────────────
# 설정 로드
# ─────────────────────────────────────────────

def load_dotenv(env_path: Path = ENV_FILE_PATH) -> None:
    """.env 의 값을 환경변수로 읽는다. 이미 설정된 환경변수가 우선한다."""
    candidates = [
        env_path,
        Path(__file__).resolve().parent / ".env",
        Path.cwd() / ".env",
    ]
    target_path = next((p for p in candidates if p.is_file()), None)
    if target_path is None:
        return

    if _external_load_dotenv is not None:
        _external_load_dotenv(dotenv_path=target_path, override=False)
        return

    with target_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _require_key(raw: dict[str, Any], key: str, context: str = "") -> Any:
    if raw.get(key) is None:
        prefix = f"[{context}] " if context else ""
        raise KeyError(f"{prefix}설정 파일에 필요한 값이 없습니다: {key}")
    return raw[key]


def parse_fill_mode(value: Any) -> str:
    key = str(value).strip().lower()
    mapping = {"loc": "loc", "limit": "limit", "지정가": "limit"}
    if key not in mapping:
        raise ValueError(f"execution_mode 는 loc 또는 limit(지정가)여야 합니다: {value!r}")
    return mapping[key]


def parse_band_mode(value: Any, ticker: str = "") -> str:
    if value is None or str(value).strip() == "":
        prof = DEFAULT_BAND_PROFILES.get(ticker.upper())
        return prof.mode if prof is not None else "symmetric"
    key = str(value).strip().lower()
    if key not in {"symmetric", "asymmetric_clamped"}:
        raise ValueError(
            f"[{ticker}] band_mode 는 symmetric 또는 asymmetric_clamped 여야 합니다: {value!r}"
        )
    return key


def _parse_ticker_entry(
    raw: dict[str, Any],
    default_ticker: str | None = None,
) -> TickerEntry:
    """단일 종목 블록(state + strategy_config)을 파싱한다."""
    strat = raw.get("strategy_config")
    params: dict[str, Any] = dict(raw)
    if isinstance(strat, dict):
        params.update(strat)

    ticker_val = params.get("ticker") or default_ticker
    if not ticker_val:
        raise KeyError("설정 파일에 필요한 값이 없습니다: ticker")
    ticker = str(ticker_val).strip().upper()

    atr_period = int(params.get("atr_period", DEFAULT_ATR_PERIOD))
    if atr_period <= 0:
        raise ValueError(f"[{ticker}] atr_period 는 1 이상의 정수여야 합니다: {atr_period}")

    multiplier_raw = params.get("multiplier_m", params.get("trade_multiplier"))
    if multiplier_raw is None:
        multiplier_m = 0.25
    else:
        multiplier_m = float(multiplier_raw)

    if multiplier_m <= 0:
        raise ValueError(f"[{ticker}] multiplier_m 은 0보다 커야 합니다: {multiplier_m}")

    default_prof = DEFAULT_BAND_PROFILES.get(ticker, BandProfile())
    clamp_low = float(params.get("band_clamp_low", default_prof.clamp_low))
    clamp_high = float(params.get("band_clamp_high", default_prof.clamp_high))
    if clamp_low <= 0 or clamp_high < clamp_low:
        raise ValueError(
            f"[{ticker}] 밴드 클램프 범위가 유효하지 않습니다: {clamp_low} ~ {clamp_high}"
        )

    baseline = float(_require_key(raw, "baseline", ticker))
    milestone_mult = float(params.get("milestone_multiple", DEFAULT_MILESTONE_MULTIPLE))
    if milestone_mult <= 0:
        raise ValueError(
            f"[{ticker}] milestone 설정이 유효하지 않습니다: {milestone_mult}"
        )
    # 고점 되돌림 인출 신호: 0 이면 꺼짐 (기본)
    high_dd = float(params.get("high_withdraw_drawdown_pct", 0.0) or 0.0)
    if not (0.0 <= high_dd < 1.0):
        raise ValueError(
            f"[{ticker}] high_withdraw_drawdown_pct 는 0 이상 1 미만이어야 합니다: {high_dd}"
        )
    high_lookback = int(params.get("high_lookback_days", DEFAULT_HIGH_LOOKBACK_DAYS))
    if high_lookback <= 0:
        raise ValueError(
            f"[{ticker}] high_lookback_days 는 1 이상의 정수여야 합니다: {high_lookback}"
        )

    state: dict[str, Any] = {
        "ticker": ticker,
        "baseline": baseline,
        "shares": int(float(_require_key(raw, "shares", ticker))),
        "operating_cash": float(_require_key(raw, "operating_cash", ticker)),
    }

    use_constant = bool(params.get("use_constant_baseline", False))
    cfg: dict[str, Any] = {
        "ticker": ticker,
        "lookback_period": str(params.get("lookback_period", "2y")),
        "atr_period": atr_period,
        "buy_atr_mult": float(_require_key(params, "buy_atr_mult", ticker)),
        "sell_atr_mult": float(_require_key(params, "sell_atr_mult", ticker)),
        "multiplier_m": multiplier_m,
        "use_constant_baseline": use_constant,
        "baseline_target": float(params.get("baseline_target", 0.0)),
        "keep_min_one_share": bool(params.get("keep_min_one_share", True)),
        "fill_mode": parse_fill_mode(
            params.get("execution_mode", params.get("fill_mode", "loc"))
        ),
        "band_mode": parse_band_mode(params.get("band_mode"), ticker),
        "band_clamp_low": clamp_low,
        "band_clamp_high": clamp_high,
        "milestone_multiple": milestone_mult,
        "high_withdraw_drawdown_pct": high_dd,
        "high_lookback_days": high_lookback,
    }
    cfg["baseline_mode"] = "constant" if cfg["use_constant_baseline"] else "card"
    return TickerEntry(ticker=ticker, state=state, cfg=cfg)


def load_portfolio_entries(path: Path = STATE_FILE_PATH) -> list[TickerEntry]:
    """다중 종목 포트폴리오 JSON을 로드한다."""
    if not path.exists():
        raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

    load_dotenv(ENV_FILE_PATH)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, dict):
        raise ValueError(f"설정 파일 최상위 구조가 JSON 객체가 아닙니다: {path}")

    if "baseline" in raw:
        return [_parse_ticker_entry(raw)]

    entries: list[TickerEntry] = []
    seen_tickers: set[str] = set()
    for key, sub_raw in raw.items():
        if isinstance(sub_raw, dict) and "baseline" in sub_raw:
            entry = _parse_ticker_entry(sub_raw, default_ticker=str(key))
            if entry.ticker in seen_tickers:
                raise ValueError(f"중복된 종목 설정이 발견되었습니다: {entry.ticker}")
            seen_tickers.add(entry.ticker)
            entries.append(entry)

    if not entries:
        raise ValueError(f"설정 파일에서 유효한 종목 항목을 찾지 못했습니다: {path}")

    return entries


def load_all_states_and_configs(
    path: Path = STATE_FILE_PATH,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(state, cfg) 튜플 리스트 형태로 다중 종목 설정을 반환한다."""
    return [(e.state, e.cfg) for e in load_portfolio_entries(path)]


def load_state_and_config(path: Path = STATE_FILE_PATH) -> tuple[dict[str, Any], dict[str, Any]]:
    """첫 번째 종목의 (state, cfg)를 반환한다."""
    entries = load_portfolio_entries(path)
    first = entries[0]
    return first.state, first.cfg


# ─────────────────────────────────────────────
# 데이터 및 ATR 계산
# ─────────────────────────────────────────────

def download_daily_raw(ticker: str, period: str) -> pd.DataFrame:
    """yfinance 일봉 OHLC 원본을 조회한다 (컬럼 평탄화 포함, 빈 결과는 빈 DataFrame)."""
    df = yf.download(
        ticker,
        period=period,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        hist = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
        df = hist if hist is not None else pd.DataFrame()
    if df is not None and not df.empty and hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)
    return df


def fetch_ohlc(ticker: str, period: str) -> pd.DataFrame:
    df = download_daily_raw(ticker, period)
    if df is None or df.empty:
        raise RuntimeError(f"{ticker} 일봉 데이터를 불러오지 못했습니다.")

    required_cols = ["Open", "High", "Low", "Close"]
    missing = [col for col in required_cols if col not in df.columns]
    if missing:
        raise RuntimeError(f"{ticker} 일봉 데이터에 필수 컬럼이 없습니다: {', '.join(missing)}")

    df = df[required_cols].dropna().copy()
    df = df[df["Close"].astype(float) > 0].copy()
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]

    now_et = datetime.now(ZoneInfo("America/New_York"))
    if not df.empty and df.index[-1].date() == now_et.date():
        if now_et.hour < 16 or (now_et.hour == 16 and now_et.minute < 15):
            df = df.iloc[:-1]

    if df.empty:
        raise RuntimeError(f"{ticker} 유효한 확정 일봉 데이터가 없습니다.")
    return df


def rolling_high_series(close: pd.Series, lookback: int) -> pd.Series:
    """각 봉까지 최근 lookback개 종가의 최고값 (고점 되돌림 신호용)."""
    return close.rolling(lookback, min_periods=1).max()


def attach_wilder_atr(raw_df: pd.DataFrame, atr_period: int) -> pd.DataFrame:
    """Wilder ATR 을 'ATR' 컬럼으로 붙인다 (워밍업 구간은 제거)."""
    if atr_period <= 0:
        raise ValueError(f"atr_period 는 1 이상의 정수여야 합니다: {atr_period}")

    df = raw_df.copy()
    if df.empty or len(df) <= atr_period:
        df["ATR"] = pd.Series(dtype="float64", index=df.index)
        return df.iloc[0:0].copy()

    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs = [float("nan")]
    for i in range(1, len(closes)):
        trs.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )

    atr_series = [float("nan")] * len(closes)
    curr_atr = sum(trs[1 : atr_period + 1]) / float(atr_period)
    atr_series[atr_period] = curr_atr
    for i in range(atr_period + 1, len(closes)):
        curr_atr = (curr_atr * (atr_period - 1) + trs[i]) / float(atr_period)
        atr_series[i] = curr_atr

    df["ATR"] = atr_series
    return df.dropna(subset=["ATR"]).copy()


# ─────────────────────────────────────────────
# 주문 규칙 (다중 종목 공통)
# ─────────────────────────────────────────────

def effective_baseline(baseline: float, cfg: dict[str, Any]) -> float:
    """고정 기준선은 use_constant_baseline 이 켜져 있고 baseline_target > 0 일 때만 사용."""
    if cfg.get("use_constant_baseline") and float(cfg.get("baseline_target", 0.0)) > 0:
        return float(cfg["baseline_target"])
    return float(baseline)


def compute_health(cash: float, base: float) -> float:
    """운영현금 건강도 H = min(100%, C ÷ B)."""
    return min(1.0, max(0.0, cash / base)) if base > 0 else 0.0


def buy_factor(health: float, full_buy: float = HEALTH_FULL_BUY) -> float:
    """Buy factor BM = min(1, H ÷ full_buy). 기본 full_buy = 35%."""
    if full_buy <= 0:
        return 0.0
    return min(1.0, max(0.0, health) / full_buy)


def income_for_sale(proceeds: float, health: float) -> float:
    """매도 대금 중 사용자에게 나가는 수입. 건강도 50% 미만이면 0."""
    return proceeds * INCOME_RATE * health if health >= HEALTH_INCOME_MIN else 0.0


def band_health_multipliers(
    health: float,
    band_mode: str,
    clamp_low: float = 0.5,
    clamp_high: float = 1.8,
) -> tuple[float, float]:
    """밴드 모드별 매수/매도 배율."""
    if band_mode == "asymmetric_clamped":
        safe_h = max(float(health), 1e-4)
        return (
            min(max(1.0 / safe_h, clamp_low), clamp_high),
            min(max(safe_h, clamp_low), clamp_high),
        )
    return 1.0, 1.0


def compute_order_levels(
    baseline: float,
    shares: float,
    cash: float,
    ref_close: float,
    ref_atr: float,
    cfg: dict[str, Any],
    rolling_high: float | None = None,
    prev_rolling_high: float | None = None,
    prev_close: float | None = None,
) -> dict[str, Any]:
    """단일 종목의 오늘 지정가·정수 수량 계획 및 인출 신호를 계산한다.

    인출 신호 = 마일스톤(주식 평가액 ≥ B × milestone_multiple) OR
    고점 되돌림(종가가 최근 N일 최고 종가 × (1 − d) 이하로 '처음' 내려온 날).
    고점 되돌림은 cfg['high_withdraw_drawdown_pct'] > 0 이고 전일 고점·전전일 값이 있을 때만 평가한다.
    """
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])
    keep_min_one = bool(cfg.get("keep_min_one_share", True))

    safe_close = max(0.0, float(ref_close))
    safe_atr = max(0.0, float(ref_atr))
    safe_cash = max(0.0, float(cash))
    int_shares = int(math.floor(shares))
    anchor_baseline = float(baseline)

    base = effective_baseline(anchor_baseline, cfg)
    atr_pct = (safe_atr / safe_close) if safe_close > 0 else 0.0
    tx_size = round(base * atr_pct * mult_m, 2)
    health = compute_health(safe_cash, base)
    bm = buy_factor(health, float(cfg.get("health_full_buy", HEALTH_FULL_BUY)))
    buy_budget = round(tx_size * bm, 2)

    milestone_mult = float(cfg.get("milestone_multiple", DEFAULT_MILESTONE_MULTIPLE))
    position_value = round(int_shares * safe_close, 2)
    total_equity = round(position_value + safe_cash, 2)
    milestone_threshold = round(base * milestone_mult, 2)
    milestone_triggered = base > 0 and position_value >= milestone_threshold

    high_dd = float(cfg.get("high_withdraw_drawdown_pct", 0.0) or 0.0)
    high_threshold = 0.0
    high_triggered = False
    if (
        high_dd > 0
        and rolling_high is not None
        and prev_rolling_high is not None
        and prev_close is not None
        and safe_close > 0
        and float(prev_close) > 0
        and float(rolling_high) > 0
        and float(prev_rolling_high) > 0
    ):
        high_threshold = round(float(rolling_high) * (1.0 - high_dd), 2)
        today_below = safe_close <= float(rolling_high) * (1.0 - high_dd)
        prev_below = float(prev_close) <= float(prev_rolling_high) * (1.0 - high_dd)
        # ponytail: '내려온 첫날'만 발동 — 전일 비교로 반복을 막아 별도 상태 필드가 필요 없다
        high_triggered = today_below and not prev_below
    withdraw_triggered = milestone_triggered or high_triggered

    plan: dict[str, Any] = {
        "ticker": cfg.get("ticker", ""),
        "state_baseline": round(anchor_baseline, 2),
        "effective_baseline": round(base, 2),
        "atr_pct": atr_pct,
        "health": health,
        "buy_factor": bm,
        "tx_size": tx_size,
        "buy_budget": buy_budget,
        "e_price": 0.0,
        "buy_limit": 0.0,
        "sell_limit": 0.0,
        "buy_amount": 0.0,
        "sell_amount": 0.0,
        "total_budget": 0.0,
        "buy_qty": 0,
        "sell_qty": 0,
        "day_one_qty": 0,
        "income_if_sold": 0.0,
        "band_mode": "",
        "band_h_buy": 1.0,
        "band_h_sell": 1.0,
        "position_value": position_value,
        "total_equity": total_equity,
        "milestone_threshold": milestone_threshold,
        "milestone_triggered": milestone_triggered,
        "high_withdraw_threshold": high_threshold,
        "high_withdraw_triggered": high_triggered,
        "withdraw_triggered": withdraw_triggered,
        "notes": [],
    }

    if int_shares <= 0:
        day_one_qty = int(math.floor(base / safe_close)) if safe_close > 0 else 0
        plan["day_one_qty"] = day_one_qty
        plan["notes"].append(
            f"보유수량 0 — E 계산 불가. 초기 진입 기준 약 {day_one_qty:,}주(B÷현재가) 검토"
        )
        return plan

    e_price = base / int_shares
    plan["e_price"] = round(e_price, 2)
    band_mode = parse_band_mode(cfg.get("band_mode"), str(cfg.get("ticker", "")))
    clamp_low = float(cfg.get("band_clamp_low", 0.5))
    clamp_high = float(cfg.get("band_clamp_high", 1.8))
    h_buy, h_sell = band_health_multipliers(health, band_mode, clamp_low, clamp_high)
    plan["band_mode"] = band_mode
    plan["band_h_buy"] = round(h_buy, 4)
    plan["band_h_sell"] = round(h_sell, 4)

    raw_buy_limit = e_price - buy_mult * h_buy * safe_atr
    if raw_buy_limit <= 0:
        plan["notes"].append("매수 지정가가 0 이하(E − ATR×배수 ≤ 0) — 오늘은 매수 주문 없음")
    else:
        buy_limit = round(raw_buy_limit, 2)
        plan["buy_limit"] = buy_limit
        if buy_limit > 0:
            raw_qty = int(math.floor(buy_budget / buy_limit))
            affordable = int(math.floor(safe_cash / buy_limit))
            buy_qty = max(0, min(raw_qty, affordable))
            plan["buy_qty"] = buy_qty
            plan["buy_amount"] = round(buy_qty * buy_limit, 2)
    if health <= 0:
        plan["notes"].append("건강도 0% — 매수 중단 (매도 대금으로 현금을 다시 채울 때까지)")

    sell_limit = round(e_price + sell_mult * h_sell * safe_atr, 2)
    plan["sell_limit"] = sell_limit
    if sell_limit > 0:
        max_sellable = max(0, int_shares - 1) if keep_min_one else int_shares
        sell_qty = min(max_sellable, int(math.floor(tx_size / sell_limit)))
        plan["sell_qty"] = sell_qty
        plan["sell_amount"] = round(sell_qty * sell_limit, 2)
        if keep_min_one and int_shares == 1:
            plan["notes"].append("최소 1주 유지 규칙(E 정의 보존) — 매도 주문 보류")

    plan["income_if_sold"] = round(income_for_sale(plan["sell_amount"], health), 2)
    plan["total_budget"] = round(plan["buy_amount"] + plan["sell_amount"], 2)

    if health < HEALTH_INCOME_MIN:
        plan["notes"].append("건강도 50% 미만 — 매도 대금 현금 복구 우선")

    return plan


def compute_portfolio_plans(
    entries: list[TickerEntry],
    market_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """다중 종목 목록과 종목별 시세({ticker: {"date": ..., "close": ..., "atr": ...}})를 받아
    종목별 주문 계획 리스트를 반환한다.
    """
    results: list[dict[str, Any]] = []
    for entry in entries:
        mdata = market_map[entry.ticker]
        plan = compute_order_levels(
            baseline=entry.state["baseline"],
            shares=entry.state["shares"],
            cash=entry.state["operating_cash"],
            ref_close=float(mdata["close"]),
            ref_atr=float(mdata["atr"]),
            cfg=entry.cfg,
            rolling_high=mdata.get("rolling_high"),
            prev_rolling_high=mdata.get("prev_rolling_high"),
            prev_close=mdata.get("prev_close"),
        )
        results.append(
            {
                "ticker": entry.ticker,
                "state": entry.state,
                "cfg": entry.cfg,
                "date": mdata.get("date", ""),
                "close": float(mdata["close"]),
                "atr": float(mdata["atr"]),
                "plan": plan,
            }
        )
    return results


def summarize_portfolio_plans(items: list[dict[str, Any]]) -> dict[str, float]:
    """다중 종목 주문 계획의 총 매수/매도/수입/통합예산을 집계한다."""
    total_buy = round(sum(item["plan"]["buy_amount"] for item in items), 2)
    total_sell = round(sum(item["plan"]["sell_amount"] for item in items), 2)
    total_income = round(sum(item["plan"]["income_if_sold"] for item in items), 2)
    combined_budget = round(sum(item["plan"]["total_budget"] for item in items), 2)
    return {
        "total_buy_amount": total_buy,
        "total_sell_amount": total_sell,
        "total_expected_income": total_income,
        "combined_budget": combined_budget,
    }