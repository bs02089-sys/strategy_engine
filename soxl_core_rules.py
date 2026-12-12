"""SOXL 코어 포지션(ATR) 공통 규칙.

실전 주문 계획(soxl_core_atr.py), 알림기(soxl_atr_loc_notifier.py),
백테스트(soxl_core_atr_backtest.py)가 동일한 핵심 계산 함수를 사용한다.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import pandas as pd
import yfinance as yf

try:
    from dotenv import load_dotenv as _external_load_dotenv
except ImportError:
    _external_load_dotenv = None

STATE_FILE_PATH = Path("soxl_portfolio_state.json")
ENV_FILE_PATH = Path(".env")
LEGACY_REVIEW_BLOCK_KEY = ">>>_REVIEW_AFTER_1Y_OPTIMIZATION_<<<"
DEFAULT_ATR_PERIOD = 14

# 전략 카드 규칙
HEALTH_FULL_BUY = 0.35      # Buy factor BM = min(1, H ÷ 35%)
HEALTH_INCOME_MIN = 0.50    # 건강도 50% 미만이면 수입(income) 없음
INCOME_RATE = 0.50          # income = 매도대금 × 50% × H
BASELINE_GROWTH = 0.10      # 매수 후 B += 매수금액 × 10% (고정 기준선이 꺼져 있을 때)

FILL_LABELS = {"loc": "LOC", "limit": "지정가"}

# 백테스트 전용 기준선 변형 기본값
DEFAULT_B_RAISE_PCT = 0.10
DEFAULT_HYBRID_KEEP_RAISED_B = True
DEFAULT_HYBRID_MIN_HEALTH = 0.50
DEFAULT_HYBRID_MAX_RAISES = 5


# ─────────────────────────────────────────────
# 설정 로드
# ─────────────────────────────────────────────

def load_dotenv(env_path: Path = ENV_FILE_PATH) -> None:
    """.env 의 값을 환경변수로 읽는다. 이미 설정된 환경변수가 우선한다."""
    if _external_load_dotenv is not None:
        _external_load_dotenv(dotenv_path=env_path, override=False)
        return

    if not env_path.exists():
        return

    with env_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _first_present(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if raw.get(key) is not None:
            return raw[key]
    raise KeyError(f"설정 파일에 필요한 값이 없습니다: {' 또는 '.join(keys)}")


def _require_dict(parent: dict[str, Any], key: str) -> dict[str, Any]:
    val = parent.get(key)
    if not isinstance(val, dict):
        raise KeyError(f"설정 파일에 필수 객체(dict)가 없거나 올바르지 않습니다: {key}")
    return val


def parse_fill_mode(value: Any) -> str:
    key = str(value).strip().lower()
    mapping = {"loc": "loc", "limit": "limit", "지정가": "limit"}
    if key not in mapping:
        raise ValueError(f"execution_mode 는 loc 또는 limit(지정가)여야 합니다: {value!r}")
    return mapping[key]


def _resolve_param_source(raw: dict[str, Any], strat: dict[str, Any]) -> dict[str, Any]:
    """전략 파라미터 소스를 결정한다.

    우선순위:
    1) strategy_config 안에 직접 정의된 값
    2) 과거 호환용 legacy 리뷰 블록(있을 경우 fallback)
    3) 최상위 raw 객체(fallback)
    """
    merged: dict[str, Any] = {}
    if isinstance(raw, dict):
        merged.update(raw)

    legacy_review = strat.get(LEGACY_REVIEW_BLOCK_KEY)
    if isinstance(legacy_review, dict):
        merged.update(legacy_review)

    merged.update(strat)
    return merged


def load_state_and_config(path: Path = STATE_FILE_PATH) -> tuple[dict[str, Any], dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

    load_dotenv(ENV_FILE_PATH)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, dict):
        raise ValueError(f"설정 파일 최상위 구조가 JSON 객체가 아닙니다: {path}")

    state = {
        "baseline_b": float(_first_present(raw, "baseline", "baseline_b")),
        "shares_n": float(_first_present(raw, "shares", "shares_n")),
        "operating_cash_c": float(_first_present(raw, "operating_cash", "operating_cash_c")),
    }

    strat = _require_dict(raw, "strategy_config")
    params = _resolve_param_source(raw, strat)

    atr_period = int(params.get("atr_period", DEFAULT_ATR_PERIOD))
    if atr_period <= 0:
        raise ValueError(f"atr_period 는 1 이상의 정수여야 합니다: {atr_period}")

    ticker_val = strat.get("ticker") or raw.get("ticker")
    if not ticker_val:
        raise KeyError("설정 파일에 필요한 값이 없습니다: ticker")

    use_constant = bool(params.get("use_constant_baseline", True))

    cfg: dict[str, Any] = {
        "ticker": str(ticker_val).strip().upper(),
        "lookback_period": str(params.get("lookback_period", "2y")),
        "atr_period": atr_period,
        "buy_atr_mult": float(_first_present(params, "buy_atr_mult")),
        "sell_atr_mult": float(_first_present(params, "sell_atr_mult")),
        "multiplier_m": float(_first_present(params, "multiplier_m")),
        "use_constant_baseline": use_constant,
        "baseline_target": float(params.get("baseline_target", 0.0)),
        "b_raise_pct": float(params.get("b_raise_pct", DEFAULT_B_RAISE_PCT)),
        "hybrid_keep_raised_b": bool(
            params.get("hybrid_keep_raised_b", DEFAULT_HYBRID_KEEP_RAISED_B)
        ),
        "hybrid_min_health": float(params.get("hybrid_min_health", DEFAULT_HYBRID_MIN_HEALTH)),
        "hybrid_max_raises": int(params.get("hybrid_max_raises", DEFAULT_HYBRID_MAX_RAISES)),
        "fill_mode": parse_fill_mode(params.get("execution_mode", params.get("fill_mode", "loc"))),
    }
    cfg["baseline_mode"] = "constant" if cfg["use_constant_baseline"] else "card"
    return state, cfg


# ─────────────────────────────────────────────
# 데이터 및 ATR 계산
# ─────────────────────────────────────────────

def fetch_ohlc(ticker: str, period: str) -> pd.DataFrame:
    df = yf.download(
        ticker,
        period=period,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"{ticker} 일봉 데이터를 불러오지 못했습니다.")

    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    required_cols = ["Open", "High", "Low", "Close"]
    missing = [col for col in required_cols if col not in df.columns]
    if missing:
        raise RuntimeError(f"{ticker} 일봉 데이터에 필수 컬럼이 없습니다: {', '.join(missing)}")

    df = df[required_cols].dropna().copy()
    df = df[df["Close"].astype(float) > 0].copy()
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    if df.empty:
        raise RuntimeError(f"{ticker} 유효한 일봉 데이터가 없습니다.")
    return df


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
# 주문 규칙 (카드)
# ─────────────────────────────────────────────

def effective_baseline(baseline_b: float, cfg: dict[str, Any]) -> float:
    """고정 기준선은 use_constant_baseline 이 켜져 있고 baseline_target > 0 일 때만 사용."""
    if cfg.get("use_constant_baseline") and float(cfg.get("baseline_target", 0.0)) > 0:
        return float(cfg["baseline_target"])
    return float(baseline_b)


def compute_health(cash_c: float, base: float) -> float:
    """운영현금 건강도 H = min(100%, C ÷ Ops Target). Ops Target = B."""
    return min(1.0, max(0.0, cash_c / base)) if base > 0 else 0.0


def buy_factor(health: float) -> float:
    """Buy factor BM = min(1, H ÷ 35%)."""
    return min(1.0, max(0.0, health) / HEALTH_FULL_BUY)


def income_for_sale(proceeds: float, health: float) -> float:
    """매도 대금 중 사용자에게 나가는 수입. 건강도 50% 미만이면 0."""
    return proceeds * INCOME_RATE * health if health >= HEALTH_INCOME_MIN else 0.0


def compute_order_levels(
    baseline_b: float,
    shares_n: float,
    cash_c: float,
    ref_close: float,
    ref_atr: float,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """오늘의 지정가·수량 계획. 실전과 백테스트가 공통으로 사용한다."""
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])

    safe_close = max(0.0, float(ref_close))
    safe_atr = max(0.0, float(ref_atr))
    safe_cash = max(0.0, float(cash_c))

    base = effective_baseline(baseline_b, cfg)
    atr_pct = (safe_atr / safe_close) if safe_close > 0 else 0.0
    tx_size = round(base * atr_pct * mult_m, 2)
    health = compute_health(safe_cash, base)
    bm = buy_factor(health)
    buy_budget = round(tx_size * bm, 2)

    plan: dict[str, Any] = {
        "state_baseline_b": round(float(baseline_b), 2),
        "effective_baseline": round(base, 2),
        "health": health,
        "buy_factor": bm,
        "tx_size": tx_size,
        "buy_budget": buy_budget,
        "e_price": 0.0,
        "buy_limit": 0.0,
        "sell_limit": 0.0,
        "buy_qty": 0,
        "sell_qty": 0,
        "day_one_qty": 0,
        "income_if_sold": 0.0,
        "notes": [],
    }

    if shares_n <= 0:
        day_one_qty = int(math.floor(base / safe_close)) if safe_close > 0 else 0
        plan["day_one_qty"] = day_one_qty
        plan["notes"].append(
            f"보유수량 0 — E 계산 불가. 카드 Day one 규칙: 시장가로 약 {day_one_qty:,}주(B÷현재가) 먼저 매수"
        )
        return plan

    e_price = base / shares_n
    plan["e_price"] = round(e_price, 2)

    raw_buy_limit = e_price - buy_mult * safe_atr
    if raw_buy_limit <= 0:
        plan["notes"].append("매수 지정가가 0 이하(E − ATR×배수 ≤ 0) — 오늘은 매수 주문 없음")
    else:
        buy_limit = round(raw_buy_limit, 2)
        plan["buy_limit"] = buy_limit
        if buy_limit > 0:
            raw_qty = int(math.floor(buy_budget / buy_limit))
            affordable = int(math.floor(safe_cash / buy_limit))
            plan["buy_qty"] = max(0, min(raw_qty, affordable))
        if health <= 0:
            plan["notes"].append("건강도 0% — 매수 중단 (매도 대금으로 현금을 다시 채울 때까지)")

    sell_limit = round(e_price + sell_mult * safe_atr, 2)
    plan["sell_limit"] = sell_limit
    if sell_limit > 0:
        plan["sell_qty"] = min(int(math.floor(shares_n)), int(math.floor(tx_size / sell_limit)))
    plan["income_if_sold"] = round(income_for_sale(plan["sell_qty"] * sell_limit, health), 2)

    return plan