import json
import math
from pathlib import Path
import numpy as np
import pandas as pd
import yfinance as yf

STATE_FILE_PATH = Path("soxl_portfolio_state.json")
REVIEW_BLOCK_KEY = ">>>_REVIEW_AFTER_1Y_OPTIMIZATION_<<<"

# 현금 고갈 방지를 위한 최소 현금건강도 기준 (%)
MIN_HEALTH_PCT = 15.0

BUY_MULTS = [1.5, 2.0, 2.5, 3.0]
SELL_MULTS = [0.50, 0.75, 1.00, 1.25, 1.50]

# 워크 포워드 롤링 윈도우 설정 (거래일 기준)
WF_TRAIN_DAYS = 252
WF_TEST_DAYS = 126
WF_STEP_DAYS = 63

# 시작 시점 민감도 분석용 주요 기준일 (데이터 범위에 맞춰 자동 필터링)
SENSITIVITY_START_DATES = [
    "2021-12-27",  # 고점 부근 진입
    "2022-10-14",  # 저점 부근 진입
    "2024-01-03",  # 연초 진입
    "2024-07-10",  # 2024년 하반기 조정 직전 진입
    "2024-12-30",  # 최근 2년 구간 시작점
    "2025-04-07",  # 2025년 변동성 구간 진입
]


def load_state_and_config(path: Path = STATE_FILE_PATH) -> tuple[dict, dict]:
  if not path.exists():
    raise FileNotFoundError(f"설정 파일이 없습니다: {path}")

  with path.open("r", encoding="utf-8") as f:
    raw = json.load(f)

  state = {
      "baseline_b": float(raw["baseline_b"]),
      "shares_n": float(raw["shares_n"]),
      "operating_cash_c": float(raw["operating_cash_c"]),
  }

  strat = raw["strategy_config"]
  opt_target = strat[REVIEW_BLOCK_KEY]

  cfg = {
      "ticker": str(strat["ticker"]),
      "lookback_period": str(strat["lookback_period"]),
      "atr_period": int(strat["atr_period"]),
      "buy_atr_mult": float(opt_target["buy_atr_mult"]),
      "sell_atr_mult": float(opt_target["sell_atr_mult"]),
      "multiplier_m": float(opt_target["multiplier_m"]),
      "use_constant_baseline": bool(opt_target["use_constant_baseline"]),
      "baseline_target": float(opt_target["baseline_target"]),
  }
  return state, cfg


def fetch_soxl_data(
    ticker: str,
    period: str,
    atr_period: int,
) -> pd.DataFrame:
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

  df["ATR14"] = atr_series
  return df.dropna(subset=["ATR14"]).copy()


def _calc_health_pct(cash: float, base: float) -> float:
  if base <= 0:
    return 0.0
  return min(1.0, max(0.0, cash / base)) * 100.0


def simulate_pair_orders(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    buy_mult: float,
    sell_mult: float,
) -> dict[str, float]:
  use_const = bool(cfg["use_constant_baseline"])
  base_target = float(cfg["baseline_target"])
  mult_m = float(cfg["multiplier_m"])

  init_b = float(state["baseline_b"])
  init_n = float(state["shares_n"])
  init_c = float(state["operating_cash_c"])

  b = base_target if use_const else init_b
  n = init_n
  c = init_c

  start_close = float(df["Close"].iloc[0])
  init_total_capital = max(1.0, c + (n * start_close))

  buy_fills = 0
  sell_fills = 0
  min_h_pct = _calc_health_pct(c, b)
  equity_curve = [init_total_capital]

  for i in range(1, len(df)):
    prev_close = float(df["Close"].iloc[i - 1])
    prev_atr = float(df["ATR14"].iloc[i - 1])
    day_low = float(df["Low"].iloc[i])
    day_high = float(df["High"].iloc[i])
    curr_close = float(df["Close"].iloc[i])

    if n > 0 and prev_close > 0 and prev_atr > 0:
      effective_b = base_target if use_const else b
      e_price = effective_b / n
      buy_limit = max(0.01, e_price - (buy_mult * prev_atr))
      sell_limit = e_price + (sell_mult * prev_atr)

      atr_pct = prev_atr / prev_close
      target_t = effective_b * atr_pct * mult_m

      health_h = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
      buy_bm = min(1.0, health_h + 0.35)
      buy_budget = target_t * buy_bm

      raw_buy_qty = (
          int(math.floor(buy_budget / buy_limit)) if buy_limit > 0 else 0
      )
      max_affordable_qty = (
          int(math.floor(c / buy_limit)) if buy_limit > 0 else 0
      )
      buy_qty = min(raw_buy_qty, max_affordable_qty)

      sell_qty = (
          min(int(n), int(math.floor(target_t / sell_limit)))
          if sell_limit > 0
          else 0
      )

      if buy_qty > 0 and day_low <= buy_limit:
        buy_cost = buy_qty * buy_limit
        if not use_const:
          b = round(b + (buy_cost * 0.10), 2)
        c = round(c - buy_cost, 2)
        n = round(n + buy_qty, 4)
        buy_fills += 1

      elif sell_qty > 0 and day_high >= sell_limit:
        health_before = min(1.0, max(0.0, c / b)) if b > 0 else 0.0
        proceeds = sell_qty * sell_limit
        income = (
            proceeds * 0.50 * health_before if health_before >= 0.50 else 0.0
        )
        retained = max(0.0, proceeds - income)
        c = round(c + retained, 2)
        n = round(n - sell_qty, 4)
        sell_fills += 1

    curr_h_pct = _calc_health_pct(c, b)
    if curr_h_pct < min_h_pct:
      min_h_pct = curr_h_pct

    equity_curve.append(c + (n * curr_close))

  eq = pd.Series(equity_curve, index=df.index)
  rets = eq.pct_change().dropna()
  if len(rets) > 1 and float(rets.std()) > 0:
    sharpe = float((rets.mean() / rets.std()) * math.sqrt(252.0))
  else:
    sharpe = 0.0

  tot_ret_pct = ((float(eq.iloc[-1]) / float(eq.iloc[0])) - 1.0) * 100.0
  rolling_max = eq.cummax()
  drawdown = (eq - rolling_max) / rolling_max
  mdd_pct = float(drawdown.min()) * 100.0 if len(drawdown) > 0 else 0.0
  final_h_pct = round(_calc_health_pct(c, b), 1)

  return {
      "sharpe": round(sharpe, 2),
      "total_return_pct": round(tot_ret_pct, 2),
      "mdd_pct": round(mdd_pct, 2),
      "buy_fills": buy_fills,
      "sell_fills": sell_fills,
      "min_h_pct": round(min_h_pct, 1),
      "final_h_pct": final_h_pct,
      "final_c": round(c, 2),
  }


def select_best_params_in_sample(
    train_df: pd.DataFrame, state: dict, cfg: dict
) -> tuple[float, float, dict[str, float]]:
  best_tuple = None
  for buy_m in BUY_MULTS:
    for sell_m in SELL_MULTS:
      metrics = simulate_pair_orders(train_df, state, cfg, buy_m, sell_m)
      cash_ok = metrics["final_h_pct"] >= MIN_HEALTH_PCT
      score_key = (
          cash_ok,
          metrics["sharpe"],
          metrics["total_return_pct"],
          metrics["min_h_pct"],
      )
      if best_tuple is None or score_key > best_tuple[0]:
        best_tuple = (score_key, buy_m, sell_m, metrics)
  assert best_tuple is not None
  return best_tuple[1], best_tuple[2], best_tuple[3]


def run_walk_forward(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    train_days: int = WF_TRAIN_DAYS,
    test_days: int = WF_TEST_DAYS,
    step_days: int = WF_STEP_DAYS,
) -> pd.DataFrame:
  rows: list[dict] = []
  total_len = len(df)
  fold = 1

  start_idx = 0
  while start_idx + train_days + test_days <= total_len:
    train_slice = df.iloc[start_idx : start_idx + train_days]
    test_slice = df.iloc[
        start_idx + train_days : start_idx + train_days + test_days
    ]

    best_buy, best_sell, _ = select_best_params_in_sample(
        train_slice, state, cfg
    )
    oos = simulate_pair_orders(test_slice, state, cfg, best_buy, best_sell)

    rows.append({
        "Fold": fold,
        "Train": (
            f"{train_slice.index[0].date()}~{train_slice.index[-1].date()}"
        ),
        "OOS_Test": (
            f"{test_slice.index[0].date()}~{test_slice.index[-1].date()}"
        ),
        "선택승수": f"{best_buy:.1f}/{best_sell:.2f}",
        "OOS수익률(%)": oos["total_return_pct"],
        "OOS샤프": oos["sharpe"],
        "최저H(%)": oos["min_h_pct"],
        "최종H(%)": oos["final_h_pct"],
    })

    fold += 1
    start_idx += step_days

  return pd.DataFrame(rows)


def run_start_date_sensitivity(
    df: pd.DataFrame,
    state: dict,
    cfg: dict,
    buy_mult: float,
    sell_mult: float,
) -> pd.DataFrame:
  rows: list[dict] = []
  end_date = df.index[-1].date()

  for raw_date in SENSITIVITY_START_DATES:
    target_ts = pd.Timestamp(raw_date)
    candidates = df.index[df.index >= target_ts]
    if len(candidates) == 0:
      continue
    actual_start = candidates[0]
    sub_df = df.loc[actual_start:]
    if len(sub_df) < 20:
      continue

    metrics = simulate_pair_orders(sub_df, state, cfg, buy_mult, sell_mult)
    bh_ret_pct = (
        (float(sub_df["Close"].iloc[-1]) / float(sub_df["Close"].iloc[0]))
        - 1.0
    ) * 100.0

    rows.append({
        "시작일": str(actual_start.date()),
        "종료일": str(end_date),
        "거래일수": len(sub_df),
        "전략수익률(%)": metrics["total_return_pct"],
        "단순보유(%)": round(bh_ret_pct, 2),
        "최저H(%)": metrics["min_h_pct"],
        "최종H(%)": metrics["final_h_pct"],
        "매수/매도": f"{metrics['buy_fills']}/{metrics['sell_fills']}",
    })

  return pd.DataFrame(rows)


def main() -> None:
  state, cfg = load_state_and_config()
  df = fetch_soxl_data(
      ticker=str(cfg["ticker"]),
      period=str(cfg["lookback_period"]),
      atr_period=int(cfg["atr_period"]),
  )

  print(
      f"전체 데이터 구간: {df.index[0].date()} ~ {df.index[-1].date()} (총"
      f" {len(df)}거래일)\n"
  )

  # 1. 워크 포워드(Walk-Forward) 검증
  wf_df = run_walk_forward(df, state, cfg)
  print("=== [1] 워크 포워드 (Out-of-Sample) 검증 결과 ===")
  if wf_df.empty:
    print(
        "데이터 길이가 워크 포워드 창 크기보다 짧습니다. WF_*_DAYS 값을 줄여"
        " 실행하세요.\n"
    )
  else:
    print(wf_df.to_string(index=False))
    print(
        f"OOS 평균 수익률: {wf_df['OOS수익률(%)'].mean():.2f}% | "
        f"OOS 평균 샤프: {wf_df['OOS샤프'].mean():.2f} | "
        f"구간 중 최저 H: {wf_df['최저H(%)'].min():.1f}%\n"
    )

  # 2. 시작 시점(고점·저점·하락장 직전 등) 민감도 비교
  ref_buy = float(cfg["buy_atr_mult"])
  ref_sell = float(cfg["sell_atr_mult"])
  sens_df = run_start_date_sensitivity(df, state, cfg, ref_buy, ref_sell)
  print(
      f"=== [2] 시작 시점 민감도 비교 (기준 승수: Buy={ref_buy:.1f} /"
      f" Sell={ref_sell:.2f}) ==="
  )
  if sens_df.empty:
    print("비교 가능한 시작 시점 데이터가 없습니다.")
  else:
    print(sens_df.to_string(index=False))


if __name__ == "__main__":
  main()