"""SOXL 3분할 스윙 전략 백테스트.

사용 예:
    python soxl_swing_backtest.py                       # 수정판, 다음날 시가 체결
    python soxl_swing_backtest.py --compare             # 원본(잔량 기준 매도) vs 수정판 vs 단순보유
    python soxl_swing_backtest.py --no-stop             # 손절 로직 전체 제거
    python soxl_swing_backtest.py --compare-stop        # 손절 O vs 손절 X vs 단순보유
    python soxl_swing_backtest.py --exec close          # 종가 체결 가정 (낙관적)
    python soxl_swing_backtest.py --start 2020-01-01 --plot result.png --trades-csv trades.csv
    python soxl_swing_backtest.py --csv soxl.csv        # 로컬 CSV (Date,Open,High,Low,Close)

체결 모델:
    - next_open: t일 종가로 신호 판단 → t+1일 시가에 체결 (기본, 현실적)
    - close:     t일 종가에 바로 체결 (원본 알림 코드의 가정, 낙관적)
    - 손절도 종가 이탈을 확인한 뒤 다음날 시가에 청산하므로 갭하락 손실이 반영된다.
    - 수수료/슬리피지는 --fee (편도 비율, 기본 0.05%)로 근사한다.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace

import pandas as pd

from soxl_swing_bot import Config, PositionState, apply_order, compute_signals, decide


# ---------------------------------------------------------------------------
# 데이터
# ---------------------------------------------------------------------------
def load_prices(ticker: str, start: str, end: str | None, csv: str | None) -> pd.DataFrame:
    if csv:
        df = pd.read_csv(csv, index_col=0, parse_dates=True)
    else:
        import yfinance as yf

        df = yf.download(ticker, start=start, end=end, interval="1d", auto_adjust=True, progress=False)
        if df is None or df.empty:
            raise SystemExit(f"[{ticker}] 데이터를 불러오지 못했습니다.")
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.index = pd.to_datetime(df.index).tz_localize(None)
    return df.sort_index()


# ---------------------------------------------------------------------------
# 백테스트 엔진
# ---------------------------------------------------------------------------
@dataclass
class Result:
    name: str
    equity: pd.Series
    invested: pd.Series  # 일별 보유 여부(bool)
    fills: pd.DataFrame
    cycles: pd.DataFrame
    open_shares: float
    open_avg: float = 0.0  # 종료 시점 미청산 포지션 평단
    last_close: float = 0.0


def run_backtest(raw: pd.DataFrame, cfg: Config, exec_mode: str = "next_open",
                 fee: float = 0.0005, name: str = "strategy") -> Result:
    df = compute_signals(raw, cfg).dropna(subset=["ma_trend", "boll_lower", "support_5d", "macd_hist"])

    state = PositionState()
    cash = cfg.total_budget
    pending = None
    fills, cycles, eq, inv = [], [], [], []
    cyc_start_cash, cyc_start_date, cyc_stopped = None, None, False

    for ts, row in df.iterrows():
        date = ts.strftime("%Y-%m-%d")
        close = float(row["Close"])

        def execute(order, px):
            nonlocal cash, cyc_start_cash, cyc_start_date, cyc_stopped
            was_flat = state.shares <= 0
            # 매수 시 수수료를 감안해 사용 가능 현금을 줄여 잡는다
            fill = apply_order(cfg, state, order, px * (1 + fee if order.kind == "BUY" else 1 - fee),
                               max_cash=cash)
            if fill is None:
                return
            cash += fill.cash_flow
            if was_flat and fill.kind == "BUY":
                cyc_start_cash, cyc_start_date, cyc_stopped = cash - fill.cash_flow, date, False
            if fill.kind == "STOP_LOSS":
                cyc_stopped = True
            fills.append({
                "date": date, "label": fill.label, "shares": fill.shares, "price": fill.price,
                "cash_after": cash, "shares_after": state.shares, "avg_entry": state.avg_entry,
            })
            if state.shares <= 0 and cyc_start_cash is not None:
                cycles.append({
                    "start": cyc_start_date, "end": date, "stopped": cyc_stopped,
                    "pnl": cash - cyc_start_cash,
                    "pnl_pct_of_budget": (cash - cyc_start_cash) / cfg.total_budget * 100,
                })
                cyc_start_cash = None

        # (1) 전일 신호 주문을 오늘 시가에 체결
        if pending is not None:
            execute(pending, float(row["Open"]))
            pending = None

        # (2) 오늘 종가 기준 신호 판단
        order = decide(cfg, state, row, date)
        if order is not None:
            if exec_mode == "close":
                execute(order, close)
            else:
                pending = order

        eq.append(cash + state.shares * close)
        inv.append(state.shares > 0)

    return Result(
        name=name,
        equity=pd.Series(eq, index=df.index),
        invested=pd.Series(inv, index=df.index),
        fills=pd.DataFrame(fills),
        cycles=pd.DataFrame(cycles),
        open_shares=state.shares,
        open_avg=state.avg_entry,
        last_close=float(df['Close'].iloc[-1]),
    )


def buy_and_hold(raw: pd.DataFrame, cfg: Config, index: pd.Index) -> Result:
    close = raw["Close"].reindex(index)
    eq = cfg.total_budget * close / close.iloc[0]
    return Result("Buy&Hold", eq, pd.Series(True, index=index), pd.DataFrame(), pd.DataFrame(), 0.0)


# ---------------------------------------------------------------------------
# 성과 요약
# ---------------------------------------------------------------------------
def summarize(r: Result, budget: float) -> dict:
    eq = r.equity
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    total = eq.iloc[-1] / budget - 1
    cagr = (eq.iloc[-1] / budget) ** (1 / years) - 1 if eq.iloc[-1] > 0 else -1.0
    mdd = (eq / eq.cummax() - 1).min()
    cyc, fl = r.cycles, r.fills
    n_cyc = len(cyc)
    return {
        "전략": r.name,
        "총수익률%": round(total * 100, 1),
        "CAGR%": round(cagr * 100, 1),
        "MDD%": round(mdd * 100, 1),
        "투자일비중%": round(r.invested.mean() * 100, 1),
        "사이클수": n_cyc,
        "승률%": round((cyc["pnl"] > 0).mean() * 100, 1) if n_cyc else None,
        "손절사이클": int(cyc["stopped"].sum()) if n_cyc else 0,
        "평균사이클손익%(예산)": round(cyc["pnl_pct_of_budget"].mean(), 2) if n_cyc else None,
        "매수": int(fl["label"].str.startswith("BUY").sum()) if len(fl) else 0,
        "매도": int(fl["label"].str.startswith("SELL").sum()) if len(fl) else 0,
        "손절": int((fl["label"] == "STOP_LOSS").sum()) if len(fl) else 0,
        "종료시 잔여주": round(r.open_shares, 4),
        "미청산 평가손익%(평단대비)": round((r.last_close / r.open_avg - 1) * 100, 1) if r.open_shares > 0 else None,
        "미청산 평가금액$": round(r.open_shares * r.last_close, 1) if r.open_shares > 0 else None,
    }


def plot(results: list[Result], path: str) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib가 없어 그래프를 건너뜁니다 (pip install matplotlib).")
        return
    fig, ax = plt.subplots(figsize=(11, 5))
    for r in results:
        ax.plot(r.equity.index, r.equity / r.equity.iloc[0], label=r.name, linewidth=1.2)
    ax.set_yscale("log")
    ax.set_title("Equity (normalized, log)")
    ax.legend()
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    print(f"그래프 저장: {path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="SOXL 3분할 스윙 백테스트")
    p.add_argument("--ticker", default="SOXL")
    p.add_argument("--start", default="2011-01-01")
    p.add_argument("--end", default=None)
    p.add_argument("--csv", default=None, help="로컬 CSV 사용 (yfinance 대체)")
    p.add_argument("--exec", dest="exec_mode", choices=["next_open", "close"], default="next_open")
    p.add_argument("--fee", type=float, default=0.0005, help="편도 수수료+슬리피지 비율")
    p.add_argument("--compare", action="store_true", help="원본 매도방식 vs 수정판 vs 단순보유")
    p.add_argument("--no-stop", action="store_true", help="손절 로직 전체 제거 (매도 신호로만 청산)")
    p.add_argument("--compare-stop", action="store_true", help="손절 O vs 손절 X 비교")
    p.add_argument("--integer", action="store_true", help="정수 주식만 거래")
    p.add_argument("--plot", default=None, help="그래프 저장 경로 (png)")
    p.add_argument("--trades-csv", default=None, help="체결 내역 저장 경로")
    args = p.parse_args()

    raw = load_prices(args.ticker, args.start, args.end, args.csv)
    base = Config(fractional=not args.integer, use_stop_loss=not args.no_stop)

    runs = [(f"수정판({'손절 X' if args.no_stop else '손절 O'})", base)]
    if args.compare:
        runs.insert(0, ("원본(잔량 기준 매도)", replace(base, sell_basis="remaining", boll_ddof=1)))
    if args.compare_stop:
        runs = [("수정판(손절 O)", replace(base, use_stop_loss=True)),
                ("수정판(손절 X)", replace(base, use_stop_loss=False))]

    results = [run_backtest(raw, c, args.exec_mode, args.fee, name) for name, c in runs]
    results.append(buy_and_hold(raw, base, results[0].equity.index))

    start, end = results[0].equity.index[[0, -1]]
    print(f"\n기간: {start:%Y-%m-%d} ~ {end:%Y-%m-%d} | 체결: {args.exec_mode} | "
          f"수수료: {args.fee*100:.3f}% | 예산: ${base.total_budget:,.0f}\n")
    table = pd.DataFrame([summarize(r, base.total_budget) for r in results]).set_index("전략")
    print(table.T.to_string())
    print("\n※ 전략 수익률은 예산 전체 기준이라 현금 비중이 큽니다(투자일비중 참고). "
          "MDD와 사이클 손익을 함께 보세요.")

    main_res = results[-2]
    if len(main_res.cycles):
        print("\n[최근 사이클 5개]")
        print(main_res.cycles.tail(5).round(2).to_string(index=False))

    if args.trades_csv and len(main_res.fills):
        main_res.fills.to_csv(args.trades_csv, index=False)
        print(f"체결 내역 저장: {args.trades_csv}")
    if args.plot:
        plot(results, args.plot)


if __name__ == "__main__":
    main()