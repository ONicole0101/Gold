from __future__ import annotations

import argparse
import contextlib
import inspect
import io
import os
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

import pandas as pd
import requests

from finmind_auth import get_finmind_auth_headers, require_finmind_token

SCRIPT_VERSION = "chips-static-v20260601-v3-standalone-quiet"
DEFAULT_OUTPUT_FILE = "AllStatic_Chips.csv"
DEFAULT_PROBE_STOCK_ID = "2330"

# Keep third-party libraries quiet before importing project modules.
os.environ.setdefault("LOGURU_LEVEL", "WARNING")
os.environ.setdefault("CHIP_SUPPRESS_API_LOGS", "1")
warnings.filterwarnings("ignore", category=Warning)

try:
    from loguru import logger

    logger.remove()
    logger.add(sys.stderr, level="WARNING")
except Exception:
    pass

try:
    import config  # type: ignore
except Exception:
    config = None

try:
    from data_sources import (
        get_chip_analysis,
        get_finmind_token_status,
        get_finmind_user_info,
        get_per_120d_stats,
        log_finmind_static_event,
    )
except Exception as exc:  # fail late with a clear message
    get_chip_analysis = None  # type: ignore
    get_finmind_token_status = None  # type: ignore
    get_finmind_user_info = None  # type: ignore
    get_per_120d_stats = None  # type: ignore
    log_finmind_static_event = None  # type: ignore
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

CHIP_DATA_COLS = [
    "chip_trend_days",
    "chip_concentration_threshold",
    "chip_latest_date",
    "chip_available_days",
    "short_margin_ratio_pct",
    "short_margin_ratio_pct_t0",
    "short_margin_ratio_pct_t1",
    "short_margin_ratio_pct_t2",
    "short_margin_ratio_score",
    "margin_cost_line",
    "margin_cost_line_t0",
    "margin_cost_line_t1",
    "margin_cost_line_t2",
    "margin_maintenance",
    "margin_maintenance_t0",
    "margin_maintenance_t1",
    "margin_maintenance_t2",
    "margin_maintenance_ma5",
    "margin_maintenance_120d_low",
    "margin_maintenance_120d_high",
    "margin_maintenance_120d_status",
    "margin_cost_status",
    "margin_maintenance_status",
    "margin_purchase_change",
    "margin_purchase_change_t0",
    "margin_purchase_change_t1",
    "margin_purchase_change_t2",
    "margin_purchase_change_score",
    "short_sale_change",
    "short_sale_change_t0",
    "short_sale_change_t1",
    "short_sale_change_t2",
    "short_sale_change_score",
    "chip_concentration_pct",
    "chip_concentration_pct_t0",
    "chip_concentration_pct_t1",
    "chip_concentration_pct_t2",
    "chip_date_t0",
    "chip_date_t1",
    "chip_date_t2",
    "chip_concentration_score",
    "main_force_net",
    "main_force_net_t0",
    "main_force_net_t1",
    "main_force_net_t2",
    "main_force_score",
    "broker_diff",
    "broker_diff_t0",
    "broker_diff_t1",
    "broker_diff_t2",
    "broker_diff_score",
    "foreign_investor_net",
    "foreign_investor_net_t0",
    "foreign_investor_net_t1",
    "foreign_investor_net_t2",
    "foreign_investor_net_score",
    "active_etf_net_t0",
    "active_etf_net_t1",
    "active_etf_net_t2",
    "active_etf_partial_t0",
    "active_etf_partial_t1",
    "active_etf_partial_t2",
    "investment_trust_net",
    "investment_trust_net_t0",
    "investment_trust_net_t1",
    "investment_trust_net_t2",
    "investment_trust_net_score",
    "dealer_net",
    "dealer_net_t0",
    "dealer_net_t1",
    "dealer_net_t2",
    "dealer_net_score",
    "institutional_total_net",
    "institutional_total_net_t0",
    "institutional_total_net_t1",
    "institutional_total_net_t2",
    "institutional_total_net_score",
    "chip_concentration_avg_20d",
    "chip_signal_state",
    "chip_signal_text",
]

FINMIND_META_COLS = [
    "finmind_token_status",
    "finmind_token_source",
    "finmind_token_masked",
    "finmind_user_count",
    "finmind_api_request_limit",
    "finmind_remain",
    "finmind_usage_checked_at",
]

ORDERED_COLS = ["stock_id", "name"] + CHIP_DATA_COLS + [
    "chips_updated_at",
    "chips_status",
    "chips_reason",
] + FINMIND_META_COLS

VALUATION_COLS = [
    "per_latest", "per_latest_date", "per_120d_high", "per_120d_low",
    "per_latest_is_prev",
    "valuation_updated_at", "valuation_status", "valuation_reason",
] + FINMIND_META_COLS
VALUATION_ORDERED_COLS = ["stock_id", "name"] + VALUATION_COLS

NOISY_LOG_PATTERNS = (
    "chip analysis request:",
    "chip analysis response status:",
    "Login success",
)

_LAST_FINMIND_USAGE_INFO: dict | None = None


def now_utc_str() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def cfg(name: str, default: Any = None) -> Any:
    value = os.getenv(name)
    if value not in (None, ""):
        return value
    if config is not None and getattr(config, name, None) not in (None, ""):
        return getattr(config, name)
    return default


def read_bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def read_int(value: Any, default: int, min_value: int = 1, max_value: int = 999) -> int:
    try:
        num = int(float(str(value).strip()))
    except Exception:
        num = int(default)
    return max(min_value, min(num, max_value))


def read_float(value: Any, default: float, min_value: float = 0.0, max_value: float = 100.0) -> float:
    try:
        num = float(str(value).strip())
    except Exception:
        num = float(default)
    return max(min_value, min(num, max_value))


def compact_text(text: Any, max_len: int = 180) -> str:
    text = " ".join(str(text or "").replace("\n", " ").split())
    return text if len(text) <= max_len else text[: max_len - 3] + "..."


def resolve_csv_file(csv_file: str | None = None) -> str:
    return str(csv_file or cfg("CSV_FILE", "stocks.csv"))


def resolve_output_file(output_file: str | None = None) -> str:
    return str(
        output_file
        or os.getenv("STATIC_CHIPS_FILE")
        or cfg("STATIC_CHIP_OUTPUT_FILE")
        or cfg("STATIC_CHIPS_OUTPUT_FILE")
        or DEFAULT_OUTPUT_FILE
    )


def resolve_valuation_output_file(output_file: str | None = None) -> str:
    return str(
        output_file
        or os.getenv("STATIC_VALUATION_OUTPUT_FILE")
        or cfg("STATIC_VALUATION_OUTPUT_FILE")
        or "AllStatic_Valuation.csv"
    )


def normalize_finmind_usage_info(info: dict | None) -> dict:
    info = info or {}
    return {
        "finmind_token_status": info.get("login_status") or ("ok" if info.get("token_present") else "missing_token"),
        "finmind_token_source": info.get("token_source") or "",
        "finmind_token_masked": info.get("token_masked") or "",
        "finmind_user_count": info.get("user_count"),
        "finmind_api_request_limit": info.get("api_request_limit"),
        "finmind_remain": info.get("remain"),
        "finmind_usage_checked_at": now_utc_str(),
    }


def get_finmind_usage() -> dict:
    global _LAST_FINMIND_USAGE_INFO
    info = get_finmind_user_info(
        write_log=True, source="generate_static_chips")

    used = int(info.get("user_count") or 0)
    limit = int(info.get("api_request_limit") or 0)
    remain = info.get("remain")
    remain = int(remain or 0) if remain is not None else 0

    token_msg = (
        f"token_present={info.get('token_present')}, "
        f"source={info.get('token_source')}, "
        f"token={info.get('token_masked')}, "
        f"login={info.get('login_status')}"
    )

    _LAST_FINMIND_USAGE_INFO = info
    print(f"FinMind token: {token_msg}", flush=True)
    print(f"FinMind usage: {used}/{limit}, remain={remain}", flush=True)
    return info


def apply_finmind_usage_to_row(row: dict, info: dict | None = None) -> dict:
    global _LAST_FINMIND_USAGE_INFO
    if info is None:
        info = _LAST_FINMIND_USAGE_INFO or get_finmind_token_status()
    row.update(normalize_finmind_usage_info(info or {}))
    return row


def normalize_chips_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=ORDERED_COLS)
    df = df.copy()
    df.columns = df.columns.str.strip()
    for col in ORDERED_COLS:
        if col not in df.columns:
            df[col] = None
    df["stock_id"] = df["stock_id"].astype(str).str.strip()
    return df[ORDERED_COLS]


def read_existing_chips(path: str) -> pd.DataFrame:
    if not path or not os.path.exists(path):
        return pd.DataFrame(columns=ORDERED_COLS)
    try:
        return normalize_chips_df(pd.read_csv(path, encoding="utf-8-sig", dtype=str))
    except Exception as exc:
        print(
            f"Cannot read existing chips file, continue without preserve: {exc}", flush=True)
        return pd.DataFrame(columns=ORDERED_COLS)


def is_blank_value(value: Any) -> bool:
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except Exception:
        pass
    text = str(value).strip()
    return text == "" or text.lower() in {"nan", "none", "null"}


def has_valid_chip_data(row: dict) -> bool:
    status = str(row.get("chips_status") or "").strip().lower()
    state = str(row.get("chip_signal_state") or "").strip().lower()
    if status == "ok" and state not in {"", "no_data", "error"}:
        return True
    try:
        if int(float(str(row.get("chip_available_days") or 0))) > 0:
            return True
    except Exception:
        pass
    value_cols = [
        "chip_concentration_pct", "chip_concentration_pct_t0",
        "main_force_net", "main_force_net_t0",
        "broker_diff", "broker_diff_t0",
    ]
    return any(not is_blank_value(row.get(col)) for col in value_cols)


def has_margin_cost_attempt(row: dict) -> bool:
    """舊版輸出沒有 margin_cost_status，視為尚未抓過融資成本，需漸進式回補一次。"""
    if is_blank_value(row.get("margin_cost_status")):
        return False
    # 有歷史值卻缺 T 日值，代表是舊的無回溯填值結果，需重抓一次。
    if str(row.get("margin_cost_status")).strip().lower() == "ok" and is_blank_value(row.get("margin_cost_line_t0")):
        return False
    return True


def has_margin_maintenance_attempt(row: dict) -> bool:
    """舊版輸出沒有 margin_maintenance_status，視為尚未抓過融資維持率，需漸進式回補一次。"""
    if is_blank_value(row.get("margin_maintenance_status")):
        return False
    # 有歷史值卻缺 T 日值，代表是舊的無回溯填值結果，需重抓一次。
    if str(row.get("margin_maintenance_status")).strip().lower() == "ok" and is_blank_value(row.get("margin_maintenance_t0")):
        return False
    return True


def should_preserve_existing_row(new_row: dict, existing_row: dict | None) -> bool:
    if not existing_row or not has_valid_chip_data(existing_row):
        return False
    new_status = str(new_row.get("chips_status") or "").strip().lower()
    new_state = str(new_row.get("chip_signal_state") or "").strip().lower()
    return new_status in {"no_data", "error", "incomplete"} or new_state in {"no_data", "error"}


def row_effective_chip_date(row: dict | None) -> str:
    if not row:
        return ""
    for key in ("chip_latest_date", "chip_date_t0", "chips_updated_at"):
        value = _date_text(row.get(key))
        if value:
            return value
    return ""


def max_existing_chip_date(existing_by_id: dict[str, dict]) -> str:
    dates = [row_effective_chip_date(row) for row in existing_by_id.values()]
    dates = [value for value in dates if value]
    return max(dates) if dates else ""


def should_refresh_stock(existing_row: dict | None, latest_available_date: str) -> bool:
    if not existing_row:
        return True
    status = str(existing_row.get("chips_status") or "").strip().lower()
    if status in {"", "error", "no_data", "incomplete"}:
        return True
    if not has_valid_chip_data(existing_row):
        return True
    if not has_margin_cost_attempt(existing_row):
        return True
    if not has_margin_maintenance_attempt(existing_row):
        return True
    if is_blank_value(existing_row.get("margin_maintenance_120d_status")):
        return True
    existing_date = row_effective_chip_date(existing_row)
    if latest_available_date and existing_date != latest_available_date:
        return True
    return existing_date == ""


def pick_probe_stock(stock_list: list[dict], preferred_stock_id: str = DEFAULT_PROBE_STOCK_ID) -> tuple[int, dict] | None:
    if not stock_list:
        return None
    preferred_stock_id = str(preferred_stock_id or "").strip()
    if preferred_stock_id:
        for idx, stock in enumerate(stock_list, 1):
            if str(stock.get("stock_id") or "").strip() == preferred_stock_id:
                return idx, stock
    return 1, stock_list[0]


def atomic_write_csv(df: pd.DataFrame, path: str) -> None:
    tmp_path = path + ".tmp"
    df = normalize_chips_df(df)
    df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
    os.replace(tmp_path, path)


def normalize_valuation_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=VALUATION_ORDERED_COLS)
    df = df.copy()
    df.columns = df.columns.str.strip()
    for col in VALUATION_ORDERED_COLS:
        if col not in df.columns:
            df[col] = None
    df["stock_id"] = df["stock_id"].astype(str).str.strip()
    return df[VALUATION_ORDERED_COLS]


def atomic_write_valuation_csv(df: pd.DataFrame, path: str) -> None:
    tmp_path = path + ".tmp"
    normalize_valuation_df(df).to_csv(
        tmp_path, index=False, encoding="utf-8-sig")
    os.replace(tmp_path, path)


def load_existing_valuation_rows(output_file: str) -> dict[str, dict]:
    if not os.path.exists(output_file):
        return {}
    existing = pd.read_csv(
        output_file, encoding="utf-8-sig", dtype=str, keep_default_na=False)
    if "stock_id" not in existing.columns:
        raise ValueError(f"{output_file} missing stock_id column")
    return {
        str(row["stock_id"]).strip(): row.to_dict()
        for _, row in existing.iterrows()
        if str(row["stock_id"]).strip()
    }


def build_valuation_row(
    stock: dict,
    usage_info: dict,
    valuation: dict | None = None,
    previous_row: dict | None = None,
) -> dict:
    stock_id = str(stock.get("stock_id") or "").strip()
    row = {col: None for col in VALUATION_ORDERED_COLS}
    row["stock_id"] = stock_id
    row["name"] = stock.get("name") or ""
    row["valuation_updated_at"] = now_utc_str()

    try:
        if valuation is None:
            if get_per_120d_stats is None:
                raise RuntimeError(f"data_sources import failed: {_IMPORT_ERROR}")
            valuation = get_per_120d_stats(stock_id) or {}
        row["per_latest"] = valuation.get("per")
        row["per_latest_date"] = valuation.get("per_date")
        row["per_120d_high"] = valuation.get("per_120d_high")
        row["per_120d_low"] = valuation.get("per_120d_low")
        row["per_latest_is_prev"] = "True" if valuation.get(
            "per_is_prev") else "False"
        row["valuation_status"] = (
            "no_data" if row["per_latest"] is None else "ok")
        row["valuation_reason"] = (
            "empty" if row["per_latest"] is None else "")
    except Exception as exc:
        row["valuation_status"] = "error"
        row["valuation_reason"] = compact_text(str(exc))

    if row["per_latest"] is None and previous_row:
        previous_per = str(previous_row.get("per_latest") or "").strip()
        if previous_per:
            refresh_status = row["valuation_status"]
            for col in (
                "per_latest", "per_latest_date", "per_120d_high",
                "per_120d_low",
            ):
                value = previous_row.get(col)
                row[col] = value if str(value or "").strip() else None
            row["per_latest_is_prev"] = "True"
            row["valuation_status"] = "stale"
            row["valuation_reason"] = compact_text(
                f"refresh {refresh_status} returned no PER; retained previous value")

    row.update(normalize_finmind_usage_info(usage_info))
    return row


def should_refresh_valuation(existing_row: dict | None, latest_per_date: str) -> bool:
    """PER 漸進式增補：跨日（PER 資料日變新）重查，同日重跑僅增補缺漏/失敗列。"""
    if not existing_row:
        return True
    if str(existing_row.get("valuation_status") or "").strip().lower() != "ok":
        return True
    if is_blank_value(existing_row.get("per_latest")):
        return True
    if not latest_per_date:
        return True
    existing_date = _date_text(existing_row.get("per_latest_date")) or ""
    return existing_date != latest_per_date


def build_daily_valuation(
    stock_list: list[dict],
    output_file: str,
    usage_info: dict | None = None,
    incremental: bool = True,
) -> pd.DataFrame:
    if usage_info is None:
        usage_info = _LAST_FINMIND_USAGE_INFO or get_finmind_usage()
    if log_finmind_static_event is not None:
        log_finmind_static_event(
            "generate_static_valuation_start",
            source="generate_static_chips",
            status=usage_info.get("login_status"),
            message=f"output={output_file}, stocks={len(stock_list)}",
        )

    probe_result = None
    for attempt in range(3):
        if get_per_120d_stats is None:
            raise RuntimeError(f"data_sources import failed: {_IMPORT_ERROR}")
        probe_result = get_per_120d_stats(DEFAULT_PROBE_STOCK_ID) or {}
        if probe_result.get("per") is not None:
            break
        if attempt < 2:
            time.sleep(1)
    else:
        raise RuntimeError(
            f"PER source probe returned no value for {DEFAULT_PROBE_STOCK_ID}; "
            "valuation output was not overwritten")

    previous_rows = load_existing_valuation_rows(output_file)
    latest_per_date = _date_text(probe_result.get("per_date")) or ""
    rows = []
    skipped = 0
    for idx, stock in enumerate(stock_list, 1):
        stock_id = str(stock.get("stock_id") or "").strip()
        previous_row = previous_rows.get(stock_id)
        if (
            incremental
            and stock_id != DEFAULT_PROBE_STOCK_ID
            and not should_refresh_valuation(previous_row, latest_per_date)
        ):
            rows.append(previous_row)
            skipped += 1
            continue
        print(
            f"PER {idx}/{len(stock_list)}: {stock_id} {stock.get('name') or ''}",
            flush=True,
        )
        rows.append(build_valuation_row(
            stock,
            usage_info,
            valuation=probe_result if stock_id == DEFAULT_PROBE_STOCK_ID else None,
            previous_row=previous_row,
        ))

    final_df = normalize_valuation_df(pd.DataFrame(rows))
    atomic_write_valuation_csv(final_df, output_file)
    status_counts = (
        final_df["valuation_status"].astype(str).str.lower().value_counts().to_dict()
        if not final_df.empty else {}
    )
    if log_finmind_static_event is not None:
        log_finmind_static_event(
            "generate_static_valuation_end",
            source="generate_static_chips",
            status="completed",
            message=f"rows={len(final_df)}, skipped={skipped}, output={output_file}",
        )
    print(
        f"AllStatic valuation rebuild: {status_counts}, total={len(final_df)}, "
        f"skipped={skipped}, latest_per_date={latest_per_date or '-'}",
        flush=True,
    )
    return final_df


def fetch_active_etf_nets(dates: set[str]) -> tuple[dict[tuple[str, str], int], set[str], set[str]]:
    """Fetch each active ETF once and aggregate component changes in shares."""
    if not dates:
        return {}, set(), set()
    headers = get_finmind_auth_headers(require_finmind_token())

    def fetch(params: dict) -> list:
        response = requests.get(
            "https://api.finmindtrade.com/api/v4/data",
            headers=headers, params=params, timeout=60,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"FinMind {params['dataset']}: invalid response")
        if payload.get("status") != 200 or not isinstance(payload.get("data"), list):
            raise RuntimeError(f"FinMind {params['dataset']}: {payload.get('msg', 'invalid response')}")
        return payload["data"]

    info = fetch({"dataset": "TaiwanStockActiveETFInfo"})
    if not info or any(not isinstance(item, dict) or not str(item.get("stock_id") or "").strip() for item in info):
        raise ValueError("FinMind TaiwanStockActiveETFInfo returned an empty or invalid ETF list")
    etf_ids = sorted({str(item["stock_id"]).strip() for item in info})
    totals: dict[tuple[str, str], int] = {}
    complete_dates = set(dates)
    reported_any_dates: set[str] = set()
    for etf_id in etf_ids:
        records = fetch({
            "dataset": "TaiwanStockActiveETFHoldingChange",
            "data_id": etf_id, "start_date": min(dates), "end_date": max(dates),
        })
        reported_dates = set()
        for record in records:
            if not isinstance(record, dict):
                raise ValueError(f"Invalid holding change for ETF {etf_id}")
            date = str(record.get("date") or "")[:10]
            if date not in dates:
                continue
            component = str(record.get("component_stock_id") or "").strip()
            if not component or str(record.get("stock_id") or "").strip() != etf_id:
                raise ValueError(f"Invalid holding change for ETF {etf_id} on {date}")
            try:
                buy, sell = int(str(record["buy"])), int(str(record["sell"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid buy/sell for ETF {etf_id} on {date}") from exc
            if buy < 0 or sell < 0:
                raise ValueError(f"Negative buy/sell for ETF {etf_id} on {date}")
            reported_dates.add(date)
            key = (date, component)
            totals[key] = totals.get(key, 0) + buy - sell
        missing = dates - reported_dates
        if missing:
            print(f"Active ETF {etf_id}: no holding-change records for {', '.join(sorted(missing))}", flush=True)
        reported_any_dates.update(reported_dates)
        complete_dates.intersection_update(reported_dates)
    return totals, reported_any_dates, complete_dates


def apply_active_etf_nets(rows: list[dict]) -> None:
    def chip_date(row: dict, index: int) -> str:
        value = row.get(f"chip_date_t{index}")
        if index == 0 and is_blank_value(value):
            value = row.get("chip_latest_date")
        return "" if is_blank_value(value) else str(value)[:10]

    dates = {
        chip_date(row, i)
        for row in rows for i in range(3)
        if chip_date(row, i)
    }
    try:
        totals, reported_dates, complete_dates = fetch_active_etf_nets(dates)
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        print(f"Active ETF holding-change fetch failed: {exc}", flush=True)
        totals, reported_dates, complete_dates = {}, set(), set()
    for row in rows:
        stock_id = str(row.get("stock_id") or "").strip()
        for i in range(3):
            date = chip_date(row, i)
            row[f"active_etf_net_t{i}"] = (
                totals.get((date, stock_id), 0) if date in reported_dates else None
            )
            row[f"active_etf_partial_t{i}"] = (
                int(date not in complete_dates) if date in reported_dates else None
            )


def empty_chip_row(stock: dict) -> dict:
    row = {col: None for col in ORDERED_COLS}
    row["stock_id"] = str(stock.get("stock_id", "")).strip()
    row["name"] = stock.get("name", "")
    row["chips_updated_at"] = now_utc_str()
    row["chips_status"] = "incomplete"
    row["chips_reason"] = "not processed yet"
    return apply_finmind_usage_to_row(row)


def _filter_noisy_output(text: str) -> str:
    keep: list[str] = []
    for line in str(text or "").splitlines():
        if any(pattern in line for pattern in NOISY_LOG_PATTERNS):
            continue
        if line.strip():
            keep.append(line)
    return "\n".join(keep)


@contextlib.contextmanager
def maybe_suppress_output(enabled: bool):
    if not enabled:
        yield
        return
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        yield
    filtered = _filter_noisy_output(
        out_buf.getvalue() + "\n" + err_buf.getvalue())
    if filtered:
        print(filtered, flush=True)


def _to_records(obj: Any) -> list[dict]:
    if obj is None:
        return []
    if isinstance(obj, pd.DataFrame):
        return obj.where(pd.notna(obj), None).to_dict(orient="records")
    if isinstance(obj, list):
        return [r for r in obj if isinstance(r, dict)]
    return []


def _pick_recent_rows(chip: dict) -> list[dict]:
    for key in ("recent_rows", "recent", "daily_rows", "daily", "rows", "display", "report"):
        rows = _to_records(chip.get(key))
        if rows:
            return rows
    return []


def _row_value(row: dict, *names: str) -> Any:
    for name in names:
        if name in row and row.get(name) not in (None, ""):
            return row.get(name)
    return None


def _date_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)
    return text[:10]


def add_t0_t1_t2_fields(row: dict, chip: dict) -> None:
    rows = _pick_recent_rows(chip)
    if not rows:
        row["chip_date_t0"] = row.get("chip_latest_date")
        row["short_margin_ratio_pct_t0"] = row.get("short_margin_ratio_pct")
        row["margin_cost_line_t0"] = row.get("margin_cost_line")
        row["margin_maintenance_t0"] = row.get("margin_maintenance")
        row["chip_concentration_pct_t0"] = row.get("chip_concentration_pct")
        row["main_force_net_t0"] = row.get("main_force_net")
        row["broker_diff_t0"] = row.get("broker_diff")
        return

    # Sort newest first when date exists.
    def key_fn(r: dict) -> str:
        return str(_row_value(r, "date", "Date", "chip_latest_date", "chip_date") or "")

    sorted_rows = sorted(rows, key=key_fn, reverse=True)
    for idx, rec in enumerate(sorted_rows[:3]):
        suffix = f"t{idx}"
        row[f"chip_date_{suffix}"] = _date_text(_row_value(
            rec, "date", "Date", "chip_latest_date", "chip_date"))
        row[f"short_margin_ratio_pct_{suffix}"] = _row_value(
            rec, "short_margin_ratio_pct", "券資比%", "short_margin_ratio")
        row[f"margin_cost_line_{suffix}"] = _row_value(
            rec, "margin_cost_line", "融資成本", "margin_cost")
        row[f"margin_maintenance_{suffix}"] = _row_value(
            rec, "margin_maintenance", "融資維持率")
        row[f"chip_concentration_pct_{suffix}"] = _row_value(
            rec, "chip_concentration_pct", "籌碼集中度%", "concentration_pct")
        row[f"main_force_net_{suffix}"] = _row_value(
            rec, "main_force_net", "主力買賣超", "main_force")
        row[f"broker_diff_{suffix}"] = _row_value(rec, "broker_diff", "買賣家數差")


def call_get_chip_analysis(stock_id: str, trend_days: int, concentration_threshold: float, lookback_days: int | None, day_workers: int | None, suppress_api_logs: bool) -> dict:
    if get_chip_analysis is None:
        raise RuntimeError(f"data_sources import failed: {_IMPORT_ERROR}")
    kwargs = {
        "trend_days": trend_days,
        "concentration_threshold": concentration_threshold,
        "lookback_days": lookback_days,
        "workers": day_workers,
    }
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    with maybe_suppress_output(suppress_api_logs):
        try:
            sig = inspect.signature(get_chip_analysis)
            supported = {k: v for k, v in kwargs.items()
                         if k in sig.parameters}
            return get_chip_analysis(stock_id, **supported) or {}
        except (TypeError, ValueError):
            return get_chip_analysis(stock_id, trend_days=trend_days, concentration_threshold=concentration_threshold) or {}


def build_chip_row(stock: dict, trend_days: int, concentration_threshold: float, lookback_days: int | None = None, day_workers: int | None = None, suppress_api_logs: bool = True) -> dict:
    row = empty_chip_row(stock)
    row["chips_updated_at"] = now_utc_str()
    stock_id = str(stock.get("stock_id", "")).strip()
    try:
        chip = call_get_chip_analysis(
            stock_id, trend_days, concentration_threshold, lookback_days, day_workers, suppress_api_logs)
        for col in CHIP_DATA_COLS:
            if col in chip:
                row[col] = chip.get(col)
        add_t0_t1_t2_fields(row, chip)
        row["margin_cost_status"] = "ok" if any(
            not is_blank_value(row.get(col))
            for col in ("margin_cost_line", "margin_cost_line_t0",
                        "margin_cost_line_t1", "margin_cost_line_t2")
        ) else "empty"
        row["margin_maintenance_status"] = "ok" if any(
            not is_blank_value(row.get(col))
            for col in ("margin_maintenance", "margin_maintenance_t0",
                        "margin_maintenance_t1", "margin_maintenance_t2")
        ) else "empty"
        row["margin_maintenance_120d_status"] = "ok" if all(
            not is_blank_value(row.get(col))
            for col in ("margin_maintenance_120d_low",
                        "margin_maintenance_120d_high")
        ) else "empty"
        state = str(row.get("chip_signal_state") or "").strip().lower()
        if state and state not in {"no_data", "error"}:
            row["chips_status"] = "ok"
            row["chips_reason"] = ""
        elif state == "error":
            row["chips_status"] = "error"
            row["chips_reason"] = compact_text(
                row.get("chip_signal_text") or "籌碼資料錯誤")
        else:
            row["chips_status"] = "no_data"
            row["chips_reason"] = compact_text(
                row.get("chip_signal_text") or "籌碼資料不足")
    except Exception as exc:
        row["chips_status"] = "error"
        row["chips_reason"] = compact_text(str(exc))
    return apply_finmind_usage_to_row(row)


def load_stock_list(csv_file: str | None = None) -> list[dict]:
    csv_file = resolve_csv_file(csv_file)
    if not os.path.exists(csv_file):
        raise FileNotFoundError(f"stock csv not found: {csv_file}")
    df = pd.read_csv(csv_file, sep="\t", encoding="utf-8-sig", dtype=str)
    if len(df.columns) == 1:
        df = pd.read_csv(csv_file, encoding="utf-8-sig", dtype=str)
    df.columns = df.columns.str.strip()
    df = df.rename(columns={"Ticker": "stock_id", "Name": "name"})
    if "stock_id" not in df.columns:
        raise ValueError(f"{csv_file} missing Ticker or stock_id column")
    if "name" not in df.columns:
        df["name"] = ""
    df["stock_id"] = df["stock_id"].astype(str).str.strip()
    df["name"] = df["name"].fillna("").astype(str).str.strip()
    df = df[df["stock_id"] != ""]
    return df[["stock_id", "name"]].to_dict(orient="records")


def filter_stock_list(stock_list: list[dict], stock_id: str | None) -> list[dict]:
    stock_id = str(stock_id or "").strip()
    if not stock_id:
        return stock_list
    filtered = [stock for stock in stock_list if str(
        stock.get("stock_id") or "").strip() == stock_id]
    if not filtered:
        raise ValueError(f"stock_id not found in stock list: {stock_id}")
    return filtered


def should_log_progress(index: int, total: int, log_every: int) -> bool:
    return index == 1 or index == total or (log_every > 0 and index % log_every == 0)


def summarize_row(row: dict) -> str:
    return (
        f"{row.get('stock_id')} {row.get('name') or ''} "
        f"status={row.get('chips_status')} "
        f"date={row.get('chip_latest_date') or row.get('chip_date_t0') or '-'} "
        f"main={row.get('main_force_net') if row.get('main_force_net') is not None else row.get('main_force_net_t0') if row.get('main_force_net_t0') is not None else '-'} "
        f"diff={row.get('broker_diff') if row.get('broker_diff') is not None else row.get('broker_diff_t0') if row.get('broker_diff_t0') is not None else '-'} "
        f"state={row.get('chip_signal_state') or '-'}"
    )


def format_chip_calc_result(row: dict) -> str:
    recent_rows = _pick_recent_rows(row)
    recent_text = []
    for rec in recent_rows[:3]:
        date_text = _date_text(_row_value(
            rec, "date", "Date", "chip_date")) or "-"
        main_force = _row_value(rec, "main_force_net", "主力買賣超")
        concentration = _row_value(
            rec, "chip_concentration_pct", "籌碼集中度%", "concentration_pct")
        broker_diff = _row_value(rec, "broker_diff", "買賣家數差")
        recent_text.append(
            f"{date_text}: main_force={main_force}, concentration={concentration}, broker_diff={broker_diff}"
        )

    main_force = row.get("main_force_net_t0") if row.get(
        "main_force_net_t0") is not None else row.get("main_force_net")
    concentration = row.get("chip_concentration_pct_t0") if row.get(
        "chip_concentration_pct_t0") is not None else row.get("chip_concentration_pct")
    broker_diff = row.get("broker_diff_t0") if row.get(
        "broker_diff_t0") is not None else row.get("broker_diff")
    latest_date = row.get("chip_date_t0") or row.get("chip_latest_date") or "-"

    parts = [
        f"2330 籌碼分頁結果 date={latest_date}",
        f"main_force={main_force}",
        f"concentration={concentration}",
        f"broker_diff={broker_diff}",
    ]
    if recent_text:
        parts.append("recent=[" + " | ".join(recent_text) + "]")
    return " ; ".join(parts)


def build_static_chips(stock_list: list[dict], output_file: str, trend_days: int, concentration_threshold: float, lookback_days: int | None = None, workers: int = 1, day_workers: int | None = None, sleep_sec: float = 0.0, log_every: int = 25, verbose: bool = False, suppress_api_logs: bool = True, incremental: bool = True, probe_stock_id: str = DEFAULT_PROBE_STOCK_ID) -> pd.DataFrame:
    started = datetime.utcnow()
    existing_df = read_existing_chips(output_file)
    existing_by_id = {
        str(row.get("stock_id") or "").strip(): row
        for row in existing_df.where(pd.notna(existing_df), None).to_dict(orient="records")
        if str(row.get("stock_id") or "").strip()
    }
    try:
        get_finmind_usage()
    except Exception as exc:
        print(f"Cannot check FinMind usage, continue: {exc}", flush=True)
    total = len(stock_list)
    rows_by_index: dict[int, dict] = {}
    notable: list[str] = []
    skipped = 0
    latest_available_date = ""
    pending_items = list(enumerate(stock_list, 1))

    if incremental and existing_by_id and stock_list:
        probe = pick_probe_stock(stock_list, probe_stock_id)
        probe_row = None
        probe_idx = None
        if probe is not None:
            probe_idx, probe_stock = probe
            probe_row = build_chip_row(
                probe_stock,
                trend_days,
                concentration_threshold,
                lookback_days,
                day_workers,
                suppress_api_logs and not verbose,
            )
            latest_available_date = row_effective_chip_date(probe_row)
            rows_by_index[probe_idx] = probe_row
            print(
                f"Incremental probe: stock_id={probe_stock.get('stock_id')}, latest_date={latest_available_date or '-'}, status={probe_row.get('chips_status')}",
                flush=True,
            )
        if not latest_available_date:
            latest_available_date = max_existing_chip_date(existing_by_id)
            if latest_available_date:
                print(
                    f"Incremental probe returned no date; fallback latest existing date={latest_available_date}",
                    flush=True,
                )

        pending_items = []
        for idx, stock in enumerate(stock_list, 1):
            sid = str(stock.get("stock_id") or "").strip()
            if probe_idx == idx and idx in rows_by_index:
                continue
            existing = existing_by_id.get(sid)
            if should_refresh_stock(existing, latest_available_date):
                pending_items.append((idx, stock))
            else:
                rows_by_index[idx] = existing
                skipped += 1

    workers = max(1, min(int(workers or 1), max(len(pending_items), 1)))
    print(
        f"Build chips: total={total}, workers={workers}, trend_days={trend_days}, "
        f"threshold={concentration_threshold:g}, lookback_days={lookback_days}, output={output_file}, "
        f"incremental={incremental}, skipped={skipped}, pending={len(pending_items)}, latest_date={latest_available_date or '-'}",
        flush=True,
    )

    def task(item: tuple[int, dict]) -> tuple[int, dict]:
        idx, stock = item
        if sleep_sec and sleep_sec > 0:
            import time
            time.sleep(float(sleep_sec) * ((idx - 1) % workers))
        return idx, build_chip_row(stock, trend_days, concentration_threshold, lookback_days, day_workers, suppress_api_logs and not verbose)

    if workers <= 1:
        iterator = ((idx, task((idx, stock))[1])
                    for idx, stock in pending_items)
    else:
        executor = ThreadPoolExecutor(max_workers=workers)
        futures = {executor.submit(
            task, (idx, stock)): idx for idx, stock in pending_items}

        def completed_iter():
            try:
                for future in as_completed(futures):
                    idx = futures[future]
                    try:
                        yield future.result()
                    except Exception as exc:
                        stock = next(stock for item_idx,
                                     stock in pending_items if item_idx == idx)
                        row = empty_chip_row(stock)
                        row["chips_status"] = "error"
                        row["chips_reason"] = compact_text(str(exc))
                        yield idx, row
            finally:
                executor.shutdown(wait=True)
        iterator = completed_iter()

    completed = len(rows_by_index)
    for idx, row in iterator:
        rows_by_index[idx] = row
        completed += 1
        status = str(row.get("chips_status") or "other").lower()
        if status in {"error", "no_data"}:
            notable.append(summarize_row(row) +
                           f" reason={row.get('chips_reason') or ''}")
        if verbose or status in {"error", "no_data"} or should_log_progress(completed, total, log_every):
            print(f"[{completed}/{total}] {summarize_row(row)}", flush=True)

    rows = []
    preserved = 0
    for idx in range(1, total + 1):
        if idx not in rows_by_index:
            continue
        row = rows_by_index[idx]
        sid = str(row.get("stock_id") or "").strip()
        existing = existing_by_id.get(sid)
        if should_preserve_existing_row(row, existing):
            rows.append(existing)
            preserved += 1
        else:
            rows.append(row)
    apply_active_etf_nets(rows)
    final_df = normalize_chips_df(pd.DataFrame(rows))
    target_2330 = final_df.loc[final_df["stock_id"].astype(
        str).str.strip() == "2330"]
    if not target_2330.empty:
        print(format_chip_calc_result(target_2330.iloc[0].where(
            pd.notna(target_2330.iloc[0]), None).to_dict()), flush=True)
    atomic_write_csv(final_df, output_file)
    elapsed = (datetime.utcnow() - started).total_seconds()
    status_counts = final_df["chips_status"].astype(
        str).str.lower().value_counts().to_dict() if not final_df.empty else {}
    print(f"Done: rows={len(final_df)}, status={status_counts}, preserved={preserved}, skipped={skipped}, elapsed={elapsed:.1f}s, output={output_file}", flush=True)
    if notable and not verbose:
        print("Notable rows:", flush=True)
        for line in notable[:10]:
            print("- " + line, flush=True)
        if len(notable) > 10:
            print(f"- ... {len(notable) - 10} more", flush=True)
    return final_df


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild AllStatic_Chips.csv for broker chip data.")
    parser.add_argument("--version", action="store_true",
                        help="Print script version and exit.")
    parser.add_argument("--no-prompt", action="store_true",
                        help="Accepted for workflow compatibility; no prompts are used.")
    parser.add_argument("--csv-file", default=None,
                        help="Stock list file. Supports Ticker/Name or stock_id/name columns.")
    parser.add_argument("--output", default=None,
                        help="Chip static output file.")
    parser.add_argument("--valuation-output", default=None,
                        help="Daily PER valuation output file.")
    parser.add_argument("--stock-id", default=None,
                        help="Only run chip analysis for a single stock_id, e.g. 2330.")
    parser.add_argument("--trend-days", type=int,
                        default=None, help="Override CHIP_TREND_DAYS.")
    parser.add_argument("--concentration-threshold", type=float,
                        default=None, help="Override CHIP_CONCENTRATION_THRESHOLD.")
    parser.add_argument("--lookback-days", type=int, default=None,
                        help="Optional lookback window for implementations that support it.")
    parser.add_argument("--workers", type=int, default=None,
                        help="Parallel stock workers. Use a small value to avoid API limits.")
    parser.add_argument("--day-workers", type=int, default=None,
                        help="Optional per-stock day workers if get_chip_analysis supports it.")
    parser.add_argument("--sleep-sec", type=float, default=None,
                        help="Small request stagger between parallel tasks.")
    parser.add_argument("--log-every", type=int, default=None,
                        help="Print one progress line every N completed stocks. 0 = only errors/no_data and final summary.")
    parser.add_argument("--verbose", action="store_true", default=read_bool_env(
        "CHIP_VERBOSE", False), help="Print every stock/API result.")
    parser.add_argument("--suppress-api-logs", dest="suppress_api_logs", action="store_true",
                        default=read_bool_env("CHIP_SUPPRESS_API_LOGS", True), help="Suppress noisy API request/status logs.")
    parser.add_argument("--no-suppress-api-logs", dest="suppress_api_logs",
                        action="store_false", help="Show noisy API request/status logs.")
    parser.add_argument("--incremental", dest="incremental", action="store_true",
                        default=read_bool_env("CHIP_INCREMENTAL", True), help="Reuse existing chip/PER output and only refresh missing/stale rows.")
    parser.add_argument("--full-refresh", dest="incremental",
                        action="store_false", help="Ignore incremental skip logic and refresh every stock (chips and PER).")
    parser.add_argument("--probe-stock-id", default=None,
                        help="Benchmark stock_id used to detect the latest available chip date for incremental runs.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.version:
        print(SCRIPT_VERSION)
        return
    selected_stock_id = str(args.stock_id or os.getenv(
        "CHIP_STOCK_ID") or "").strip()
    all_stocks = load_stock_list(resolve_csv_file(args.csv_file))
    stock_list = filter_stock_list(all_stocks, selected_stock_id)
    build_static_chips(
        stock_list=stock_list,
        output_file=resolve_output_file(args.output),
        trend_days=read_int(args.trend_days if args.trend_days is not None else cfg(
            "CHIP_TREND_DAYS", 3), 3, 1, 20),
        concentration_threshold=read_float(args.concentration_threshold if args.concentration_threshold is not None else cfg(
            "CHIP_CONCENTRATION_THRESHOLD", 15), 15.0, 0.0, 100.0),
        lookback_days=read_int(args.lookback_days if args.lookback_days is not None else cfg(
            "CHIP_LOOKBACK_DAYS", 21), 21, 3, 120),
        workers=read_int(args.workers if args.workers is not None else cfg(
            "CHIP_WORKERS", 4), 4, 1, 12),
        day_workers=None if args.day_workers is None else read_int(
            args.day_workers, 1, 1, 16),
        sleep_sec=args.sleep_sec if args.sleep_sec is not None else read_float(
            cfg("CHIP_SLEEP_SEC", 0.0), 0.0, 0.0, 10.0),
        log_every=read_int(args.log_every if args.log_every is not None else cfg(
            "CHIP_LOG_EVERY", 25), 25, 0, 10000),
        verbose=bool(args.verbose),
        suppress_api_logs=bool(args.suppress_api_logs),
        incremental=bool(args.incremental),
        probe_stock_id=str(args.probe_stock_id or cfg(
            "CHIP_PROBE_STOCK_ID", DEFAULT_PROBE_STOCK_ID) or DEFAULT_PROBE_STOCK_ID).strip(),
    )
    if selected_stock_id:
        print(
            "Skip full PER refresh in single-stock chip mode.",
            flush=True,
        )
    else:
        build_daily_valuation(
            stock_list=all_stocks,
            output_file=resolve_valuation_output_file(args.valuation_output),
            usage_info=_LAST_FINMIND_USAGE_INFO,
            incremental=bool(args.incremental),
        )


if __name__ == "__main__":
    main()
