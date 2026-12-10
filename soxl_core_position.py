import json
import math
import os
from pathlib import Path
from urllib import error, request
import pandas as pd
import yfinance as yf

try:
    from dotenv import load_dotenv as _external_load_dotenv
except ImportError:
    _external_load_dotenv = None

STATE_FILE_PATH = Path("soxl_portfolio_state.json")
ENV_FILE_PATH = Path(".env")
REVIEW_BLOCK_KEY = ">>>_REVIEW_AFTER_1Y_OPTIMIZATION_<<<"
DEFAULT_ATR_PERIOD = 20
EXECUTION_MODE = "LOC"


def load_dotenv(env_path: Path = ENV_FILE_PATH) -> None:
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


def load_state_and_config(path: Path = STATE_FILE_PATH) -> tuple[dict, dict, str]:
    if not path.exists():
        raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

    load_dotenv(ENV_FILE_PATH)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    raw_baseline = raw.get("baseline", raw.get("baseline_b"))
    raw_shares = raw.get("shares", raw.get("shares_n"))
    raw_cash = raw.get("operating_cash", raw.get("operating_cash_c"))

    state = {
        "baseline_b": float(raw_baseline),
        "shares_n": int(float(raw_shares)),
        "operating_cash_c": float(raw_cash),
        "last_snapshot": raw.get("last_snapshot", {}),
    }

    strat = raw["strategy_config"]
    opt_target = strat[REVIEW_BLOCK_KEY]

    atr_period = int(strat.get("atr_period", DEFAULT_ATR_PERIOD))
    if atr_period == 14 and DEFAULT_ATR_PERIOD == 20:
        atr_period = DEFAULT_ATR_PERIOD

    cfg = {
        "ticker": str(strat["ticker"]),
        "lookback_period": str(strat["lookback_period"]),
        "atr_period": atr_period,
        "execution_mode": EXECUTION_MODE,
        "buy_atr_mult": float(opt_target["buy_atr_mult"]),
        "sell_atr_mult": float(opt_target["sell_atr_mult"]),
        "multiplier_m": float(opt_target["multiplier_m"]),
        "use_constant_baseline": bool(opt_target["use_constant_baseline"]),
        "baseline_target": float(opt_target["baseline_target"]),
    }

    env_webhook = os.environ.get("DISCORD_WEBHOOK", "").strip()
    file_webhook = str(raw.get("discord_webhook", "")).strip()
    discord_webhook = env_webhook or file_webhook
    return state, cfg, discord_webhook


def send_discord_notification(discord_webhook: str, message: str) -> None:
    if not discord_webhook:
        print("DISCORD_WEBHOOK이 설정되지 않아 알림을 건너뜁니다.")
        return

    payload = json.dumps({"content": message}).encode("utf-8")
    req = request.Request(
        discord_webhook,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "SOXL-Core-Position-Notifier/1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=10) as resp:
            if resp.status not in (200, 204):
                print(f"디스코드 알림 응답 코드 이상: {resp.status}")
    except error.URLError as exc:
        print(f"디스코드 알림 전송 실패: {exc}")


def fetch_soxl_data(ticker: str, period: str, atr_period: int) -> pd.DataFrame:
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

    df = df[["Open", "High", "Low", "Close"]].dropna().copy()
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]

    highs = df["High"].astype(float).tolist()
    lows = df["Low"].astype(float).tolist()
    closes = df["Close"].astype(float).tolist()

    trs = [float("nan")]
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)

    atr_series = [float("nan")] * len(closes)
    if len(closes) > atr_period:
        first_atr = sum(trs[1 : atr_period + 1]) / float(atr_period)
        atr_series[atr_period] = first_atr
        curr_atr = first_atr
        for i in range(atr_period + 1, len(closes)):
            curr_atr = (curr_atr * (atr_period - 1) + trs[i]) / float(atr_period)
            atr_series[i] = curr_atr

    df["ATR"] = atr_series
    df = df.dropna(subset=["ATR"]).copy()
    df["ATR_PCT"] = df["ATR"] / df["Close"]
    return df


def compute_order_plan(
    baseline_b: float,
    shares_n: int,
    cash_c: float,
    ref_close: float,
    ref_atr: float,
    cfg: dict,
) -> dict[str, float | int]:
    use_const = bool(cfg["use_constant_baseline"])
    base_target = float(cfg["baseline_target"])
    buy_mult = float(cfg["buy_atr_mult"])
    sell_mult = float(cfg["sell_atr_mult"])
    mult_m = float(cfg["multiplier_m"])

    effective_baseline = base_target if use_const else baseline_b
    e_price = (effective_baseline / shares_n) if shares_n > 0 else 0.0

    buy_limit = round(max(0.01, e_price - (buy_mult * ref_atr)), 2)
    sell_limit = round(e_price + (sell_mult * ref_atr), 2)

    atr_pct = (ref_atr / ref_close) if ref_close > 0 else 0.0
    tx_size = round(effective_baseline * atr_pct * mult_m, 2)

    raw_buy_qty = int(math.floor(tx_size / buy_limit)) if buy_limit > 0 else 0
    max_affordable_qty = int(math.floor(cash_c / buy_limit)) if buy_limit > 0 else 0
    buy_qty = min(raw_buy_qty, max_affordable_qty)
    buy_order_value = round(buy_qty * buy_limit, 2)

    sell_qty = (
        min(int(shares_n), int(math.floor(tx_size / sell_limit)))
        if (sell_limit > 0 and shares_n > 0)
        else 0
    )
    sell_order_value = round(sell_qty * sell_limit, 2)

    return {
        "effective_baseline": round(effective_baseline, 2),
        "e_price": round(e_price, 2),
        "atr_pct_display": round(atr_pct * 100.0, 2),
        "tx_size": tx_size,
        "buy_limit": buy_limit,
        "sell_limit": sell_limit,
        "buy_qty": buy_qty,
        "buy_order_value": buy_order_value,
        "sell_qty": sell_qty,
        "sell_order_value": sell_order_value,
    }


def simulate_backtest(df: pd.DataFrame, state: dict, cfg: dict) -> dict[str, float | int]:
    use_const = bool(cfg["use_constant_baseline"])
    base_target = float(cfg["baseline_target"])

    b = base_target if use_const else float(state["baseline_b"])
    n = int(state["shares_n"])
    c = float(state["operating_cash_c"])

    buy_fills = 0
    sell_fills = 0

    for i in range(1, len(df)):
        prev_close = float(df["Close"].iloc[i - 1])
        prev_atr = float(df["ATR"].iloc[i - 1])
        day_close = float(df["Close"].iloc[i])

        if n <= 0 or prev_close <= 0 or prev_atr <= 0:
            continue

        plan = compute_order_plan(
            baseline_b=b,
            shares_n=n,
            cash_c=c,
            ref_close=prev_close,
            ref_atr=prev_atr,
            cfg=cfg,
        )
        buy_limit = float(plan["buy_limit"])
        sell_limit = float(plan["sell_limit"])
        buy_qty = int(plan["buy_qty"])
        sell_qty = int(plan["sell_qty"])

        # LOC 근사: 종가 기준으로 체결 여부를 판정하고 마감가 기준으로 반영
        if buy_qty > 0 and day_close <= buy_limit:
            buy_exec_price = min(buy_limit, day_close)
            actual_buy_value = round(buy_qty * buy_exec_price, 2)
            if actual_buy_value <= c:
                if not use_const:
                    b = round(b + (actual_buy_value * 0.10), 2)
                c = round(c - actual_buy_value, 2)
                n = int(n + buy_qty)
                buy_fills += 1

        elif sell_qty > 0 and day_close >= sell_limit:
            sell_exec_price = max(sell_limit, day_close)
            actual_sell_value = round(sell_qty * sell_exec_price, 2)
            health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
            income = actual_sell_value * 0.50 * health_before if health_before >= 0.50 else 0.0
            retained = max(0.0, actual_sell_value - income)
            c = round(c + retained, 2)
            n = int(n - sell_qty)
            sell_fills += 1

    final_close = float(df["Close"].iloc[-1])
    total_asset = round(c + (n * final_close), 2)
    health_pct = round(min(1.0, max(0.0, c / b)) * 100.0, 1) if b > 0 else 0.0

    return {
        "buy_fills": buy_fills,
        "sell_fills": sell_fills,
        "final_n": int(n),
        "final_c": round(c, 2),
        "final_b": round(b, 2),
        "health_pct": health_pct,
        "total_asset": total_asset,
    }


def build_report_text(
    df: pd.DataFrame,
    cfg: dict,
    today_plan: dict[str, float | int],
    sim: dict[str, float | int],
) -> str:
    start_date = df.index[0].date()
    latest_date = df.index[-1].date()
    latest_close = float(df["Close"].iloc[-1])
    latest_atr = float(df["ATR"].iloc[-1])

    lines = [
        f"[{cfg['ticker']}] 기간: {start_date} ~ {latest_date} ({len(df)}거래일, {cfg['lookback_period']}) | 체결기준: {cfg['execution_mode']}",
        f"최근 종가: ${latest_close:,.2f} | {cfg['atr_period']}일 ATR: ${latest_atr:,.2f} ({today_plan['atr_pct_display']}%)",
        f"기준선(Baseline): ${today_plan['effective_baseline']:,.2f} (고정={cfg['use_constant_baseline']}) | 균형가격(E): ${today_plan['e_price']:,.2f} | 승수(M): {cfg['multiplier_m']} | Transaction Size: ${today_plan['tx_size']:,.2f}",
        "-" * 72,
        f"매수 LOC 기준가 (-{cfg['buy_atr_mult']}×ATR): ${today_plan['buy_limit']:,.2f} -> 주문 {today_plan['buy_qty']:,}주 (${today_plan['buy_order_value']:,.2f})",
        f"매도 LOC 기준가 (+{cfg['sell_atr_mult']}×ATR): ${today_plan['sell_limit']:,.2f} -> 주문 {today_plan['sell_qty']:,}주 (${today_plan['sell_order_value']:,.2f})",
        "-" * 72,
        f"[시뮬레이션·{cfg['execution_mode']}] 매수체결: {sim['buy_fills']}회 | 매도체결: {sim['sell_fills']}회 | 수량: {sim['final_n']:,} | 운영현금: ${sim['final_c']:,.2f} | 현금건강도(H): {sim['health_pct']}% | 총자산: ${sim['total_asset']:,.2f}",
    ]
    return "\n".join(lines)


def main() -> None:
    state, cfg, discord_webhook = load_state_and_config()
    df = fetch_soxl_data(
        ticker=str(cfg["ticker"]),
        period=str(cfg["lookback_period"]),
        atr_period=int(cfg["atr_period"]),
    )

    latest_date = df.index[-1].date()
    latest_close = float(df["Close"].iloc[-1])
    latest_atr = float(df["ATR"].iloc[-1])

    today_plan = compute_order_plan(
        baseline_b=state["baseline_b"],
        shares_n=state["shares_n"],
        cash_c=state["operating_cash_c"],
        ref_close=latest_close,
        ref_atr=latest_atr,
        cfg=cfg,
    )
    sim = simulate_backtest(df, state, cfg)

    report_text = build_report_text(df, cfg, today_plan, sim)
    print(report_text)

    discord_msg = (
        f"**[{cfg['ticker']} 코어 포지션 리포트 ({latest_date}) | {cfg['execution_mode']}]**\n"
        f"• 구간: {df.index[0].date()} ~ {latest_date} ({len(df)}거래일, {cfg['lookback_period']})\n"
        f"• 종가: ${latest_close:,.2f} | {cfg['atr_period']}일 ATR: ${latest_atr:,.2f} ({today_plan['atr_pct_display']}%)\n"
        f"• 기준선(Baseline): ${today_plan['effective_baseline']:,.2f} (고정={cfg['use_constant_baseline']}) | 균형가격(E): ${today_plan['e_price']:,.2f}\n"
        f"• 승수(M): {cfg['multiplier_m']} | Transaction Size: ${today_plan['tx_size']:,.2f}\n"
        f"• 🟢 **매수 LOC 기준가 (-{cfg['buy_atr_mult']}×ATR)**: ${today_plan['buy_limit']:,.2f} -> {today_plan['buy_qty']:,}주 (${today_plan['buy_order_value']:,.2f})\n"
        f"• 🔴 **매도 LOC 기준가 (+{cfg['sell_atr_mult']}×ATR)**: ${today_plan['sell_limit']:,.2f} -> {today_plan['sell_qty']:,}주 (${today_plan['sell_order_value']:,.2f})\n"
        f"• 시뮬레이션({cfg['execution_mode']}): 매수 {sim['buy_fills']}회 / 매도 {sim['sell_fills']}회 | 수량 {sim['final_n']:,} | 운영현금 ${sim['final_c']:,.2f} | H {sim['health_pct']}% | 총자산 ${sim['total_asset']:,.2f}"
    )
    send_discord_notification(discord_webhook, discord_msg)


if __name__ == "__main__":
    main()