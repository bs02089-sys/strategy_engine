"""SOXL/TQQQ ATR14 LOC 주문 계획 계산 및 디스코드 알림 스크립트."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib import error, request

from soxl_core_rules import (
    ENV_FILE_PATH,
    FILL_LABELS,
    STATE_FILE_PATH,
    attach_wilder_atr,
    compute_order_levels,
    fetch_ohlc,
    load_state_and_config,
)

WEBHOOK_ENV_KEYS = (
    "DISCORD_WEBHOOK",
    "DISCORD_WEBHOOK_URL",
    "SOXL_DISCORD_WEBHOOK_URL",
)

DISCORD_MAX_CHARS = 1950


def _read_env_key_from_file(env_path: Path, target_key: str) -> str:
    """지정된 .env 파일에서 target_key 값을 직접 읽는다."""
    if not env_path.exists():
        return ""

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() == target_key:
            return val.strip().strip('"').strip("'")
    return ""


def resolve_webhook_url(state_file: Path = STATE_FILE_PATH) -> str:
    """환경변수 또는 .env / 로컬 설정 파일에서 디스코드 웹훅 URL을 찾는다."""
    candidate_env_files = [
        ENV_FILE_PATH,
        Path(__file__).resolve().parent / ".env",
        state_file.resolve().parent / ".env",
    ]

    for env_key in WEBHOOK_ENV_KEYS:
        for env_path in candidate_env_files:
            file_val = _read_env_key_from_file(env_path, env_key)
            if file_val:
                return file_val

        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val

    script_dir = Path(__file__).resolve().parent
    candidate_files = [
        Path("discord_webhook.txt"),
        script_dir / "discord_webhook.txt",
        Path("webhook.json"),
        script_dir / "webhook.json",
    ]

    for file_path in candidate_files:
        if not file_path.exists():
            continue
        raw_text = file_path.read_text(encoding="utf-8").strip()
        if not raw_text:
            continue
        if file_path.suffix == ".json":
            data = json.loads(raw_text)
            if isinstance(data, dict):
                for k in ("discord_webhook", "discord_webhook_url", "webhook_url", "url"):
                    if isinstance(data.get(k), str) and data[k].strip():
                        return data[k].strip()
        else:
            first_line = raw_text.splitlines()[0].strip()
            if first_line:
                return first_line

    return ""


def extract_ticker_entries(state_path: Path) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """다중 종목 JSON에서 (ticker, pos_state, cfg) 목록을 추출한다."""
    if not state_path.exists():
        raise FileNotFoundError(f"상태 파일을 찾을 수 없습니다: {state_path}")

    raw = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("상태 JSON 최상위는 객체(dict)여야 합니다.")

    entries: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for ticker_key, pos_data in raw.items():
        if not isinstance(pos_data, dict):
            continue
        ticker = str(ticker_key).upper()
        temp_path = state_path.parent / f"._tmp_state_{ticker.lower()}.json"
        merged_payload: dict[str, Any] = {
            "ticker": ticker,
            "baseline": pos_data["baseline"],
            "shares": pos_data["shares"],
            "operating_cash": pos_data["operating_cash"],
        }
        if isinstance(pos_data.get("strategy_config"), dict):
            merged_payload["strategy_config"] = pos_data["strategy_config"]

        try:
            temp_path.write_text(json.dumps(merged_payload, ensure_ascii=False), encoding="utf-8")
            pos_state, cfg = load_state_and_config(temp_path)
        finally:
            if temp_path.exists():
                temp_path.unlink()

        pos_state["ticker"] = ticker
        cfg["ticker"] = ticker
        entries.append((ticker, pos_state, cfg))

    if not entries:
        raise ValueError("상태 JSON에서 유효한 종목 데이터를 찾지 못했습니다.")
    return entries


def build_message(
    state: dict[str, Any],
    cfg: dict[str, Any],
    ref_date: str,
    ref_close: float,
    ref_atr: float,
    plan: dict[str, Any],
) -> str:
    ticker = cfg["ticker"]
    fill_label = FILL_LABELS.get(cfg["fill_mode"], str(cfg["fill_mode"]).upper())
    health_pct = plan["health"] * 100.0
    bm_pct = plan["buy_factor"] * 100.0
    atr_pct = (ref_atr / ref_close * 100.0) if ref_close > 0 else 0.0

    buy_qty = int(plan["buy_qty"])
    buy_limit = float(plan["buy_limit"])
    buy_actual_amount = round(buy_qty * buy_limit, 2)

    sell_qty = int(plan["sell_qty"])
    sell_limit = float(plan["sell_limit"])
    sell_actual_amount = round(sell_qty * sell_limit, 2)
    combined_amount = round(buy_actual_amount + sell_actual_amount, 2)

    lines = [
        f"[{ticker} ATR{cfg['atr_period']} {fill_label} 주문 계획] ({ref_date})",
        f"- 전일 종가: ${ref_close:,.2f} | ATR{cfg['atr_period']}: ${ref_atr:,.2f} ({atr_pct:.2f}%)",
        f"- 보유수량(N): {int(state['shares']):,}주 | 운영현금(C): ${state['operating_cash']:,.2f}",
        f"- 기준선(B): ${plan['effective_baseline']:,.2f} | 평균가격(E): ${plan['e_price']:,.2f}",
        f"- 현금건강도(H): {health_pct:.1f}% | 매수비율(BM): {bm_pct:.1f}%",
    ]

    if plan["day_one_qty"] > 0:
        day_one_qty = int(plan["day_one_qty"])
        day_one_amount = round(day_one_qty * ref_close, 2)
        lines.append(
            f"- Day One 매수 제안: 시장가 ${ref_close:,.2f}({day_one_qty:,}주/${day_one_amount:,.2f})"
        )
        lines.append(f"- 총예산: ${day_one_amount:,.2f}")
    else:
        lines.append(
            f"- 매수 {fill_label}: ${buy_limit:,.2f}({buy_qty:,}주/${buy_actual_amount:,.2f})"
        )
        lines.append(
            f"- 매도 {fill_label}: ${sell_limit:,.2f}({sell_qty:,}주/${sell_actual_amount:,.2f})"
        )
        lines.append(f"- 총예산: ${combined_amount:,.2f}")

    for note in plan.get("notes", []):
        lines.append(f"  * 참고: {note}")

    return "\n".join(lines)


def send_discord_webhook(webhook_url: str, content: str, timeout: float = 10.0) -> None:
    payload = json.dumps({"content": content}, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "SOXL-ATR-Notifier/1.0",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"디스코드 웹훅 응답 이상: HTTP {resp.status}")
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"디스코드 전송 실패 (HTTP {exc.code}): {body}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"디스코드 네트워크 오류: {exc.reason}") from exc


def send_discord_messages(webhook_url: str, messages: list[str], timeout: float = 10.0) -> None:
    """여러 종목 메시지를 디스코드 2,000자 제한에 맞춰 순차 전송한다."""
    chunks: list[str] = []
    current = ""

    for msg in messages:
        candidate = msg if not current else f"{current}\n\n{msg}"
        if len(candidate) <= DISCORD_MAX_CHARS:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = msg

    if current:
        chunks.append(current)

    for chunk in chunks:
        send_discord_webhook(webhook_url, chunk, timeout=timeout)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SOXL/TQQQ ATR14 LOC 주문 계획 알림기")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=STATE_FILE_PATH,
        help="포트폴리오 상태 JSON 경로 (기본값: soxl_portfolio_state.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="디스코드로 발송하지 않고 콘솔에만 출력",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    entries = extract_ticker_entries(args.state_file)
    messages: list[str] = []

    for ticker, state, cfg in entries:
        raw_df = fetch_ohlc(ticker, cfg["lookback_period"])
        atr_df = attach_wilder_atr(raw_df, cfg["atr_period"])
        if atr_df.empty:
            raise RuntimeError(f"{ticker} ATR{cfg['atr_period']} 계산 결과가 비어 있습니다.")

        latest = atr_df.iloc[-1]
        ref_date = (
            str(atr_df.index[-1].date())
            if hasattr(atr_df.index[-1], "date")
            else str(atr_df.index[-1])
        )
        ref_close = float(latest["Close"])
        ref_atr = float(latest["ATR"])

        plan = compute_order_levels(
            baseline=state["baseline"],
            shares=state["shares"],
            cash=state["operating_cash"],
            ref_close=ref_close,
            ref_atr=ref_atr,
            cfg=cfg,
        )

        msg = build_message(state, cfg, ref_date, ref_close, ref_atr, plan)
        messages.append(msg)
        print(msg)
        print("-" * 50)

    if args.dry_run:
        print("[--dry-run] 디스코드 발송을 건너뛰었습니다.")
        return

    webhook_url = resolve_webhook_url(args.state_file)
    if not webhook_url:
        print(
            "\n[안내] 디스코드 웹훅 URL을 찾지 못했습니다. "
            ".env에 DISCORD_WEBHOOK 값을 확인해 주세요."
        )
        return

    send_discord_messages(webhook_url, messages)
    print("\n디스코드 알림을 전송했습니다.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[오류] {exc}", file=sys.stderr)
        sys.exit(1)