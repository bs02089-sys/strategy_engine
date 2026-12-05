"""SOXL 3분할 스윙 전략 백테스트 — 손절 로직 제거 버전 (단독 실행 파일).

soxl_swing_bot.py에 의존하지 않는다. (필요 패키지: pandas, numpy, yfinance, matplotlib[선택])
청산은 오직 3분할 매도 신호로만 이루어진다.

사용 예:
    python soxl_swing_backtest_nostop.py
    python soxl_swing_backtest_nostop.py --compare            # 원본 매도방식(잔량 기준) vs 수정판 vs 단순보유
    python soxl_swing_backtest_nostop.py --start 2020-01-01 --plot result.png --trades-csv trades.csv
    python soxl_swing_backtest_nostop.py --exec close         # 종가 체결 가정 (낙관적)
    python soxl_swing_backtest_nostop.py --csv soxl.csv       # 로컬 CSV (Date,Open,High,Low,Close)

체결 모델:
    - next_open: t일 종가로 신호 판단 → t+1일 시가에 체결 (기본, 현실적)
    - close:     t일 종가에 바로 체결 (낙관적)
    - 수수료/슬리피지는 --fee (편도 비율, 기본 0.05%)로 근사한다.
"""
from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd


# ===========================================================================
# 1. 전략 로직 (손절 없음)
# ===========================================================================
@dataclass(frozen=True)
class Config:
    total_budget: float = 1000.0
    # 3분할 매수 비중 (총 예산 대비)
    buy_weights: tuple = (0.30, 0.35, 0.35)
    # 3분할 매도 비중
    trend_sell_weights: tuple = (0.25, 0.35, 0.40)
    range_sell_weights: tuple = (0.40, 0.35, 0.25)
    # "initial":   매도 시작 시점 보유량 기준 + 마지막 차수 전량 청산 (수정판)
    # "remaining": 매 차수 잔여 수량 기준 (원본 코드 동작, 약 29% 잔류)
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
    kind: str  # "BUY" | "SELL"
    signal_date: str
    uptrend: bool = False


@dataclass(frozen=True)
class Fill:
    kind: str
    stage: int
    shares: float
    price: float
    cash_flow: float  # 매수 음수, 매도 양수
    label: str  # 예: "BUY_1/3", "SELL_2/3"


def planned_sell_shares(cfg: Config, state: PositionState, uptrend: bool) -> float:
    weights = cfg.trend_sell_weights if uptrend else cfg.range_sell_weights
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


def add_indicators(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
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


def add_scores(d: pd.DataFrame, cfg: Config) -> pd.DataFrame:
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


def compute_signals(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    return add_scores(add_indicators(df, cfg), cfg)


def decide(cfg: Config, state: PositionState, row, date_str: str) -> Order | None:
    """종가 기준 신호로 주문을 결정한다 (손절 없음). state는 변경하지 않는다."""
    if state.last_signal_date == date_str:
        return None

    uptrend = bool(row["is_uptrend"])

    # 1) 분할 매수
    if bool(row["buy_signal"]) and state.buy_stage < len(cfg.buy_weights):
        return Order("BUY", date_str, uptrend)

    # 2) 분할 매도
    if (
        bool(row["sell_signal"])
        and state.shares > 0
        and state.sell_stage < len(cfg.range_sell_weights)
    ):
        return Order("SELL", date_str, uptrend)

    return None


def apply_order(cfg: Config, state: PositionState, order: Order, price: float,
                max_cash: float | None = None) -> Fill | None:
    """체결가로 상태를 갱신한다. 체결 불가(현금 부족 등)면 None."""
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
# 2. 데이터
# ===========================================================================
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


# ===========================================================================
# 3. 백테스트 엔진
# ===========================================================================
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
    open_since: str = ""  # 미청산 포지션 진입일


def run_backtest(raw: pd.DataFrame, cfg: Config, exec_mode: str = "next_open",
                 fee: float = 0.0005, name: str = "strategy") -> Result:
    df = compute_signals(raw, cfg).dropna(subset=["ma_trend", "boll_lower", "support_5d", "macd_hist"])

    state = PositionState()
    cash = cfg.total_budget
    pending = None
    fills, cycles, eq, inv = [], [], [], []
    cyc_start_cash, cyc_start_date = None, ""

    for ts, row in df.iterrows():
        date = ts.strftime("%Y-%m-%d")
        close = float(row["Close"])

        def execute(order, px):
            nonlocal cash, cyc_start_cash, cyc_start_date
            was_flat = state.shares <= 0
            fill = apply_order(cfg, state, order, px * (1 + fee if order.kind == "BUY" else 1 - fee),
                               max_cash=cash)
            if fill is None:
                return
            cash += fill.cash_flow
            if was_flat and fill.kind == "BUY":
                cyc_start_cash, cyc_start_date = cash - fill.cash_flow, date
            fills.append({
                "date": date, "label": fill.label, "shares": fill.shares, "price": fill.price,
                "cash_after": cash, "shares_after": state.shares, "avg_entry": state.avg_entry,
            })
            if state.shares <= 0 and cyc_start_cash is not None:
                cycles.append({
                    "start": cyc_start_date, "end": date,
                    "days": (pd.Timestamp(date) - pd.Timestamp(cyc_start_date)).days,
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
        last_close=float(df["Close"].iloc[-1]),
        open_since=cyc_start_date if state.shares > 0 else "",
    )


def buy_and_hold(raw: pd.DataFrame, cfg: Config, index: pd.Index) -> Result:
    close = raw["Close"].reindex(index)
    eq = cfg.total_budget * close / close.iloc[0]
    return Result("Buy&Hold", eq, pd.Series(True, index=index), pd.DataFrame(), pd.DataFrame(), 0.0)


# ===========================================================================
# 4. 성과 요약 / 그래프
# ===========================================================================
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
        "청산 사이클수": n_cyc,
        "승률%": round((cyc["pnl"] > 0).mean() * 100, 1) if n_cyc else None,
        "평균사이클손익%(예산)": round(cyc["pnl_pct_of_budget"].mean(), 2) if n_cyc else None,
        "평균보유일": round(cyc["days"].mean(), 0) if n_cyc else None,
        "최장보유일": int(cyc["days"].max()) if n_cyc else None,
        "매수": int(fl["label"].str.startswith("BUY").sum()) if len(fl) else 0,
        "매도": int(fl["label"].str.startswith("SELL").sum()) if len(fl) else 0,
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


# ===========================================================================
# 5. CLI
# ===========================================================================
def main() -> None:
    p = argparse.ArgumentParser(description="SOXL 3분할 스윙 백테스트 (손절 없음)")
    p.add_argument("--ticker", default="SOXL")
    p.add_argument("--start", default="2011-01-01")
    p.add_argument("--end", default=None)
    p.add_argument("--csv", default=None, help="로컬 CSV 사용 (yfinance 대체)")
    p.add_argument("--exec", dest="exec_mode", choices=["next_open", "close"], default="next_open")
    p.add_argument("--fee", type=float, default=0.0005, help="편도 수수료+슬리피지 비율")
    p.add_argument("--compare", action="store_true", help="원본 매도방식 vs 수정판 vs 단순보유")
    p.add_argument("--integer", action="store_true", help="정수 주식만 거래")
    p.add_argument("--plot", default=None, help="그래프 저장 경로 (png)")
    p.add_argument("--trades-csv", default=None, help="체결 내역 저장 경로")
    args = p.parse_args()

    raw = load_prices(args.ticker, args.start, args.end, args.csv)
    base = Config(fractional=not args.integer)

    runs = [("수정판(손절 X)", base)]
    if args.compare:
        runs.insert(0, ("원본 매도방식(손절 X)", replace(base, sell_basis="remaining", boll_ddof=1)))

    results = [run_backtest(raw, c, args.exec_mode, args.fee, name) for name, c in runs]
    results.append(buy_and_hold(raw, base, results[0].equity.index))

    start, end = results[0].equity.index[[0, -1]]
    print(f"\n기간: {start:%Y-%m-%d} ~ {end:%Y-%m-%d} | 체결: {args.exec_mode} | "
          f"수수료: {args.fee*100:.3f}% | 예산: ${base.total_budget:,.0f} | 손절: 없음\n")
    table = pd.DataFrame([summarize(r, base.total_budget) for r in results]).set_index("전략")
    print(table.T.to_string())
    print("\n※ 전략 수익률은 예산 전체 기준이라 현금 비중이 큽니다(투자일비중 참고). "
          "MDD와 미청산 평가손익을 함께 보세요.")

    main_res = results[-2]
    if main_res.open_shares > 0:
        print(f"\n[미청산 포지션] 진입일 {main_res.open_since} | {main_res.open_shares:.4f}주 | "
              f"평단 ${main_res.open_avg:.2f} | 종가 ${main_res.last_close:.2f}")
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