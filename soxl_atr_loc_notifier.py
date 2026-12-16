import os
import json
from pathlib import Path
import requests
import yfinance as yf
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

STATE_FILE = "soxl_portfolio_state.json"


def load_env_file():
    """스크립트 위치 및 현재 작업 디렉터리의 .env에서 DISCORD_WEBHOOK을 로드"""
    candidates = [
        Path(__file__).resolve().parent / ".env",
        Path.cwd() / ".env",
    ]
    env_path = next((p for p in candidates if p.is_file()), None)
    if not env_path:
        return

    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
    except ImportError:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)


load_env_file()


def load_portfolio_state(filepath: str) -> dict:
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def get_market_data(ticker: str) -> dict:
    """장 마감 확정 일봉 기준으로 전일 종가 및 ATR14 산출"""
    df = yf.download(ticker, period="3mo", interval="1d", progress=False, auto_adjust=False)
    if df.empty or len(df) < 15:
        raise ValueError(f"{ticker} 데이터를 충분히 불러오지 못했습니다.")

    # yfinance MultiIndex 컬럼 평탄화 대응
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    df = df.dropna(subset=["High", "Low", "Close"]).copy()

    # 한국 시간 오전 6:30 이전(미국 정규장 마감 전) 실행 시 미확정 당일 캔들 제외 안전장치
    now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
    now_et = now_kst.astimezone(ZoneInfo("America/New_York"))
    last_bar_date = df.index[-1].date()

    if last_bar_date == now_et.date() and (now_et.hour < 16 or (now_et.hour == 16 and now_et.minute < 15)):
        df = df.iloc[:-1]

    # True Range 및 ATR14 (14일 단순 이동평균 롤링)
    prev_close = df["Close"].shift(1)
    tr1 = df["High"] - df["Low"]
    tr2 = (df["High"] - prev_close).abs()
    tr3 = (df["Low"] - prev_close).abs()
    df["TR"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    df["ATR14"] = df["TR"].rolling(window=14).mean()

    latest = df.iloc[-1]
    prev_date_str = df.index[-1].strftime("%Y-%m-%d")
    close_price = float(latest["Close"])
    atr14 = float(latest["ATR14"])
    atr_pct = (atr14 / close_price) * 100.0

    return {
        "prev_date": prev_date_str,
        "close": close_price,
        "atr14": atr14,
        "atr_pct": atr_pct,
    }


def calculate_order_plan(ticker: str, state: dict, market: dict) -> dict:
    effective_baseline = float(state["baseline"])
    shares = int(state["shares"])
    operating_cash = float(state["operating_cash"])

    buy_atr_mult = float(state["buy_atr_mult"])
    sell_atr_mult = float(state["sell_atr_mult"])
    base_buy_ratio = float(state["base_buy_ratio"])
    base_sell_ratio = float(state["base_sell_ratio"])

    e_price = effective_baseline / shares if shares > 0 else market["close"]
    health = (operating_cash / effective_baseline) * 100.0 if effective_baseline > 0 else 0.0

    # 현금건강도(H)에 따른 매수비율(BM) 조절
    if operating_cash <= 0 or health <= 0:
        buy_multiplier = 0.0
    elif health < 15.0:
        buy_multiplier = 0.5
    else:
        buy_multiplier = 1.0

    # LOC 지정가 계산
    buy_loc = max(0.01, round(e_price - (buy_atr_mult * market["atr14"]), 2))
    sell_loc = round(e_price + (sell_atr_mult * market["atr14"]), 2)

    # 매수 수량 및 금액
    if buy_multiplier > 0:
        alloc_cash = operating_cash * base_buy_ratio * buy_multiplier
        buy_qty = int(alloc_cash // buy_loc)
        if buy_qty == 0 and operating_cash >= buy_loc:
            buy_qty = 1
    else:
        buy_qty = 0

    buy_amount = round(buy_qty * buy_loc, 2)

    # 매도 수량 및 금액
    sell_qty = max(1, int(round(shares * base_sell_ratio))) if shares > 0 else 0
    sell_amount = round(sell_qty * sell_loc, 2)

    expected_profit = round((sell_loc - e_price) * sell_qty, 2) if sell_loc > e_price else 0.0
    total_budget = round(buy_amount + sell_amount, 2)

    return {
        "ticker": ticker,
        "prev_date": market["prev_date"],
        "close": market["close"],
        "atr14": market["atr14"],
        "atr_pct": market["atr_pct"],
        "shares": shares,
        "operating_cash": operating_cash,
        "effective_baseline": effective_baseline,
        "e_price": e_price,
        "health": health,
        "buy_multiplier": buy_multiplier * 100.0,
        "buy_loc": buy_loc,
        "buy_qty": buy_qty,
        "buy_amount": buy_amount,
        "sell_loc": sell_loc,
        "sell_qty": sell_qty,
        "sell_amount": sell_amount,
        "expected_profit": expected_profit,
        "total_budget": total_budget,
    }


def format_discord_message(plans: list[dict]) -> str:
    now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
    kst_timestamp = now_kst.strftime("%Y-%m-%d %H:%M KST")

    blocks = []
    combined_budget = 0.0

    for plan in plans:
        combined_budget += plan["total_budget"]
        lines = [
            f"[{plan['ticker']} ATR14 LOC 주문 계획] ({kst_timestamp})",
            f"- 전일 종가({plan['prev_date']}): ${plan['close']:,.2f} | ATR14: ${plan['atr14']:,.2f} ({plan['atr_pct']:.2f}%)",
            f"- 보유수량(N): {plan['shares']}주 | 운영현금(C): ${plan['operating_cash']:,.2f}",
            f"- 기준선(B=실제 매입금액): ${plan['effective_baseline']:,.2f} | 평균가격(E): ${plan['e_price']:,.2f}",
            f"- 현금건강도(H): {plan['health']:.1f}% | 매수비율(BM): {plan['buy_multiplier']:.1f}%",
            f"- 매수 LOC: ${plan['buy_loc']:,.2f}({plan['buy_qty']}주/${plan['buy_amount']:,.2f})",
            f"- 매도 LOC: ${plan['sell_loc']:,.2f}({plan['sell_qty']}주/${plan['sell_amount']:,.2f}) | 예상수입: ${plan['expected_profit']:,.2f}",
            f"- 총예산: ${plan['total_budget']:,.2f}",
        ]
        if plan["health"] <= 0:
            lines.append("  * 참고: 건강도 0% — 매수 중단 (매도 대금으로 현금을 다시 채울 때까지)")

        blocks.append("\n".join(lines))

    separator = "\n" + "-" * 50 + "\n"
    footer = f"{separator}📌통합예산: ${combined_budget:,.2f}"
    return separator.join(blocks) + footer


def send_discord_notification(message: str):
    webhook_url = os.getenv("DISCORD_WEBHOOK")
    if not webhook_url:
        raise RuntimeError("환경변수 DISCORD_WEBHOOK이 설정되지 않았습니다.")

    resp = requests.post(webhook_url, json={"content": message}, timeout=15)
    resp.raise_for_status()


def main():
    portfolio = load_portfolio_state(STATE_FILE)
    plans = []

    for ticker, state in portfolio.items():
        market = get_market_data(ticker)
        plan = calculate_order_plan(ticker, state, market)
        plans.append(plan)

    message = format_discord_message(plans)
    print(message)
    send_discord_notification(message)


if __name__ == "__main__":
    main()