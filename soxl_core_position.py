import json
import math
import os
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

TICKER = "SOXL"
STATE_FILE = Path("soxl_portfolio_state.json")

DEFAULT_STATE = {
    "baseline_b": 10000.0,
    "shares_n": 200.0,
    "operating_cash_c": 10000.0,
    "multiplier_m": 0.50,
    "fill_price": None,
    "last_snapshot": {
        "baseline_b": 10000.0,
        "shares_n": 200.0,
        "operating_cash_c": 10000.0,
    },
}

ATR_PERIOD = 14
BUY_ATR_MULT = 2.5
SELL_ATR_MULT = 1.0

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK", "").strip()


def load_state(path: Path = STATE_FILE) -> dict:
    if not path.exists():
        save_state(DEFAULT_STATE, path)
        return json.loads(json.dumps(DEFAULT_STATE))

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    baseline_b = float(data["baseline_b"])
    shares_n = float(data["shares_n"])
    operating_cash_c = float(data["operating_cash_c"])
    multiplier_m = float(data.get("multiplier_m", 0.50))
    fill_price = data.get("fill_price")
    fill_price = float(fill_price) if fill_price is not None else None

    snapshot = data.get("last_snapshot") or {
        "baseline_b": baseline_b,
        "shares_n": shares_n,
        "operating_cash_c": operating_cash_c,
    }

    return {
        "baseline_b": baseline_b,
        "shares_n": shares_n,
        "operating_cash_c": operating_cash_c,
        "multiplier_m": multiplier_m,
        "fill_price": fill_price,
        "last_snapshot": {
            "baseline_b": float(snapshot["baseline_b"]),
            "shares_n": float(snapshot["shares_n"]),
            "operating_cash_c": float(snapshot["operating_cash_c"]),
        },
    }


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")


def sync_state_from_json(state: dict) -> tuple[dict, str]:
    snap = state["last_snapshot"]
    prev_b = snap["baseline_b"]
    prev_n = snap["shares_n"]
    prev_c = snap["operating_cash_c"]

    curr_b = state["baseline_b"]
    curr_n = state["shares_n"]
    curr_c = state["operating_cash_c"]
    fill_price = state["fill_price"]

    delta_n = round(curr_n - prev_n, 4)
    note = "변동 없음"

    if delta_n > 0:
        if fill_price is None or fill_price <= 0:
            raise ValueError(
                f"누적 수량이 {prev_n:g} → {curr_n:g} (+{delta_n:g}주) 증가했습니다. "
                "soxl_portfolio_state.json의 fill_price에 실제 매수 체결가를 입력해 주세요."
            )
        buy_cost = delta_n * fill_price
        new_b = round(prev_b + (buy_cost * 0.10), 2)
        new_c = round(prev_c - buy_cost, 2)
        state["baseline_b"] = new_b
        state["operating_cash_c"] = new_c
        state["fill_price"] = None
        note = f"매수 +{delta_n:g}주 @ ${fill_price:.2f} 반영 (B: ${new_b:,.2f}, C: ${new_c:,.2f})"

    elif delta_n < 0:
        sell_qty = abs(delta_n)
        if fill_price is None or fill_price <= 0:
            raise ValueError(
                f"누적 수량이 {prev_n:g} → {curr_n:g} (-{sell_qty:g}주) 감소했습니다. "
                "soxl_portfolio_state.json의 fill_price에 실제 매도 체결가를 입력해 주세요."
            )
        ops_target = prev_b
        health_h = min(1.0, max(0.0, prev_c / ops_target)) if ops_target > 0 else 0.0
        sale_proceeds = sell_qty * fill_price
        income = sale_proceeds * 0.50 * health_h if health_h >= 0.50 else 0.0
        cash_retained = max(0.0, sale_proceeds - income)

        new_b = round(prev_b, 2)
        new_c = round(prev_c + cash_retained, 2)
        state["baseline_b"] = new_b
        state["operating_cash_c"] = new_c
        state["fill_price"] = None
        note = (
            f"매도 -{sell_qty:g}주 @ ${fill_price:.2f} 반영 "
            f"(Income: ${income:,.2f}, C: ${new_c:,.2f})"
        )

    elif round(curr_b - prev_b, 2) != 0.0 or round(curr_c - prev_c, 2) != 0.0:
        state["fill_price"] = None
        note = f"수동 값 반영 (B: ${curr_b:,.2f}, C: ${curr_c:,.2f})"

    state["last_snapshot"] = {
        "baseline_b": state["baseline_b"],
        "shares_n": state["shares_n"],
        "operating_cash_c": state["operating_cash_c"],
    }
    save_state(state)
    return state, note


def _latest_completed_us_trade_date() -> date:
    """
    미국 동부시간(America/New_York) 기준 정규장 마감(16:00 ET) 이전이면
    당일 일봉이 아직 완성되지 않은 것으로 보고 전일 날짜를 상한으로 둡니다.
    """
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    today: date = ny_now.date()
    if ny_now.time() < time(16, 0):
        return (pd.Timestamp(today) - pd.Timedelta(days=1)).date()
    return today


def fetch_daily_market_data(ticker: str, period: int = 14) -> tuple[float, float, str]:
    """
    정렬 및 중복 제거를 거쳐 가장 최근 확정된 일봉 종가, 14일 ATR, 기준일(YYYY-MM-DD)을 반환합니다.
    """
    ticker_obj = yf.Ticker(ticker.upper())
    df = ticker_obj.history(
        period="6mo",
        interval="1d",
        auto_adjust=True,
        actions=False,
    )

    if df is None or df.empty:
        df = yf.download(
            ticker.upper(),
            period="6mo",
            interval="1d",
            auto_adjust=True,
            progress=False,
            threads=False,
        )

    if df is None or df.empty:
        raise RuntimeError(f"[{ticker.upper()}] 일봉 데이터를 불러오지 못했습니다.")

    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)

    df = df.dropna(subset=["High", "Low", "Close"]).copy()
    idx = pd.to_datetime(df.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("America/New_York").tz_localize(None)
    df.index = idx

    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]

    max_date: date = _latest_completed_us_trade_date()
    mask = [pd.Timestamp(ts).date() <= max_date for ts in df.index]
    df = df.loc[mask]
    df = df[(df["High"] > 0) & (df["Low"] > 0) & (df["Close"] > 0)]

    if len(df) < period + 1:
        raise ValueError(f"ATR 계산에 필요한 일봉 데이터가 부족합니다. (현재 {len(df)}일)")

    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs: list[float] = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    atr = sum(trs[:period]) / float(period)
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / float(period)

    last_close = closes[-1]
    last_date_str = pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d")
    return round(last_close, 4), round(atr, 4), last_date_str


def calc_position_trading_plan(
    baseline_b: float,
    shares_n: float,
    operating_cash_c: float,
    price: float,
    atr_14: float,
    multiplier_m: float = 0.50,
    buy_mult: float = 2.0,
    sell_mult: float = 0.5,
) -> dict[str, float]:
    if shares_n <= 0:
        raise ValueError("누적 수량(N)은 0보다 커야 균형가격(E)을 계산할 수 있습니다.")
    if price <= 0:
        raise ValueError("현재가/기준가(Price)는 0보다 커야 합니다.")

    ops_target = baseline_b
    equilibrium_e = baseline_b / shares_n

    buy_limit = max(0.01, equilibrium_e - (buy_mult * atr_14))
    sell_limit = equilibrium_e + (sell_mult * atr_14)

    atr_pct = atr_14 / price
    target_trade_t = baseline_b * atr_pct * multiplier_m

    health_h = min(1.0, max(0.0, operating_cash_c / ops_target)) if ops_target > 0 else 0.0
    buy_factor_bm = min(1.0, health_h + 0.35)
    buy_budget = target_trade_t * buy_factor_bm

    buy_qty = int(math.floor(buy_budget / buy_limit)) if buy_limit > 0 else 0
    sell_qty = min(int(shares_n), int(math.floor(target_trade_t / sell_limit))) if sell_limit > 0 else 0

    est_sell_proceeds = sell_qty * sell_limit
    est_income = est_sell_proceeds * 0.50 * health_h if health_h >= 0.50 else 0.0
    est_cash_retained = max(0.0, est_sell_proceeds - est_income)

    return {
        "baseline_b": round(baseline_b, 2),
        "ops_target": round(ops_target, 2),
        "shares_n": round(shares_n, 4),
        "operating_cash_c": round(operating_cash_c, 2),
        "price": round(price, 2),
        "atr_14": round(atr_14, 2),
        "atr_pct": round(atr_pct * 100.0, 2),
        "equilibrium_e": round(equilibrium_e, 2),
        "buy_limit": round(buy_limit, 2),
        "sell_limit": round(sell_limit, 2),
        "target_trade_t": round(target_trade_t, 2),
        "health_h": round(health_h * 100.0, 1),
        "buy_factor_bm": round(buy_factor_bm, 4),
        "buy_budget": round(buy_budget, 2),
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
        "est_income": round(est_income, 2),
        "est_cash_retained": round(est_cash_retained, 2),
    }


def send_trading_alert(ticker: str, plan: dict[str, float], state_note: str, bar_date: str) -> bool:
    if not WEBHOOK_URL:
        raise ValueError("환경변수 DISCORD_WEBHOOK이 설정되어 있지 않습니다.")

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    content = (
        f"**{ticker.upper()}** ({now_str} · 종가({bar_date}): **${plan['price']:,.2f}** | ATR14: **${plan['atr_14']:,.2f}** / {plan['atr_pct']:.2f}%)\n"
        f"• 균형가격(E): **${plan['equilibrium_e']:,.2f}** (B: ${plan['baseline_b']:,.2f} / 누적 수량: {plan['shares_n']:g}주)\n"
        f"• **매수 지정가:** **${plan['buy_limit']:,.2f}** → 주문 수량: **{plan['buy_qty']}주** (예산: ${plan['buy_budget']:,.2f}, BM: {plan['buy_factor_bm']:.2f})\n"
        f"• **매도 지정가:** **${plan['sell_limit']:,.2f}** → 주문 수량: **{plan['sell_qty']}주** (목표 T: ${plan['target_trade_t']:,.2f})\n"
        f"• 현금 건강도(H): **{plan['health_h']:.1f}%** (C: ${plan['operating_cash_c']:,.2f}) | 매도 시 예상 Income: **${plan['est_income']:,.2f}** / 잔류현금: **${plan['est_cash_retained']:,.2f}**\n"
        f"• 상태 반영: {state_note}"
    )

    resp = requests.post(WEBHOOK_URL, json={"content": content}, timeout=10)
    resp.raise_for_status()
    return True


if __name__ == "__main__":
    state = load_state()
    state, state_note = sync_state_from_json(state)

    last_close, atr_14, bar_date = fetch_daily_market_data(ticker=TICKER, period=ATR_PERIOD)
    plan = calc_position_trading_plan(
        baseline_b=state["baseline_b"],
        shares_n=state["shares_n"],
        operating_cash_c=state["operating_cash_c"],
        price=last_close,
        atr_14=atr_14,
        multiplier_m=state["multiplier_m"],
        buy_mult=BUY_ATR_MULT,
        sell_mult=SELL_ATR_MULT,
    )

    print(
        f"[{state_note}] 기준일: {bar_date} | 종가: ${plan['price']:,.2f} | ATR14: ${plan['atr_14']:,.2f} | "
        f"B: ${plan['baseline_b']:,.2f} | 누적 수량: {plan['shares_n']:g} | C: ${plan['operating_cash_c']:,.2f} | "
        f"E: ${plan['equilibrium_e']:,.2f} | Buy: ${plan['buy_limit']:,.2f} ({plan['buy_qty']}주) | "
        f"Sell: ${plan['sell_limit']:,.2f} ({plan['sell_qty']}주)"
    )

    send_trading_alert(ticker=TICKER, plan=plan, state_note=state_note, bar_date=bar_date)