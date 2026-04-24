#!/usr/bin/env python3
"""
One-script workflow:
1) preprocess ledger CSV (trade + fiat legs only),
2) enrich rows with NBP EUR/PLN rate and rate_date,
3) generate a grouped daily EUR/PLN report.

TLS: if certificate verification fails on Windows, install certifi (`pip install certifi`)
or pass --insecure-skip-tls-verify.
"""

from __future__ import annotations

import argparse
import csv
import json
import ssl
import sys
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_INPUT_HINT = Path("resources/ledger_input.csv")
DEFAULT_PROCESSED_OUTPUT = Path("resources/ledgers_processed.csv")
DEFAULT_REPORT_OUTPUT = Path("resources/daily_report.txt")
NBP_BASE_URL = "https://api.nbp.pl/api/exchangerates/rates/A/EUR"
HTTP_TIMEOUT_SECONDS = 30
MAX_NBP_ROLLBACK_DAYS = 20
REQUIRED_COLUMNS = ("type", "subclass", "time")
RATE_EPSILON = 1e-6
EXCLUDED_SOURCE_COLUMNS = {"txid", "refid"}


@dataclass
class DayBucket:
    trade_date: date
    rate: float | None = None
    rate_date: date | None = None
    asset: str = "EUR"
    sum_amount_eur: float = 0.0
    sum_fee_eur: float = 0.0
    sum_amount_pln: float = 0.0
    sum_fee_pln: float = 0.0

    def add_row(
        self,
        amount_eur: float,
        fee_eur: float,
        rate: float,
        rate_date: date,
        asset: str,
    ) -> None:
        if self.rate is None:
            self.rate = rate
            self.rate_date = rate_date
            self.asset = asset or "EUR"
        if RATE_EPSILON < abs(self.rate - rate):
            raise ValueError(
                f"Inconsistent rate on {self.trade_date}: {self.rate} vs {rate}"
            )
        if self.rate_date != rate_date:
            raise ValueError(
                f"Inconsistent rate_date on {self.trade_date}: "
                f"{self.rate_date} vs {rate_date}"
            )

        self.sum_amount_eur += amount_eur
        self.sum_fee_eur += fee_eur
        self.sum_amount_pln += amount_eur * rate
        self.sum_fee_pln += fee_eur * rate


def detect_default_input() -> Path:
    if DEFAULT_INPUT_HINT.exists():
        return DEFAULT_INPUT_HINT
    resource_dir = Path("resources")
    if not resource_dir.exists():
        return DEFAULT_INPUT_HINT
    candidates = sorted(resource_dir.glob("*.csv"))
    if not candidates:
        return DEFAULT_INPUT_HINT
    return candidates[0]


def parse_args() -> argparse.Namespace:
    detected_default_input = detect_default_input()
    parser = argparse.ArgumentParser(
        description="Preprocess ledger CSV and build a daily EUR/PLN report."
    )
    parser.add_argument(
        "input_csv",
        nargs="?",
        type=Path,
        default=detected_default_input,
        help=f"Input CSV (default: {detected_default_input})",
    )
    parser.add_argument(
        "--processed-output",
        type=Path,
        default=DEFAULT_PROCESSED_OUTPUT,
        help=f"Processed CSV output (default: {DEFAULT_PROCESSED_OUTPUT})",
    )
    parser.add_argument(
        "--report-output",
        type=Path,
        default=DEFAULT_REPORT_OUTPUT,
        help=f"Report output text file (default: {DEFAULT_REPORT_OUTPUT})",
    )
    parser.add_argument(
        "--tax-percent",
        type=float,
        default=19.0,
        help="Tax percent applied to total Net PLN (default: 19)",
    )
    parser.add_argument(
        "--stdout-report",
        action="store_true",
        help="Also print the report to stdout",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print NBP HTTP request count to stderr",
    )
    parser.add_argument(
        "--insecure-skip-tls-verify",
        action="store_true",
        help="Skip TLS certificate verification (only if NBP requests fail otherwise)",
    )
    return parser.parse_args()


def build_ssl_context(insecure_skip_verify: bool) -> ssl.SSLContext:
    if insecure_skip_verify:
        return ssl._create_unverified_context()
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def is_weekend(value: date) -> bool:
    return 5 <= value.weekday()


def first_nbp_candidate_date(transaction_date: date) -> date:
    candidate = transaction_date - timedelta(days=1)
    while is_weekend(candidate):
        candidate -= timedelta(days=1)
    return candidate


def shift_nbp_candidate_back(candidate: date) -> date:
    candidate = candidate - timedelta(days=1)
    while is_weekend(candidate):
        candidate -= timedelta(days=1)
    return candidate


def parse_transaction_date(time_value: str) -> date:
    time_stripped = time_value.strip()
    if 10 <= len(time_stripped):
        return datetime.strptime(time_stripped[:10], "%Y-%m-%d").date()
    raise ValueError(f"Could not parse date from time={time_value!r}")


def fetch_nbp_mid(
    iso_day: str, http_request_counter: list[int], ssl_context: ssl.SSLContext
) -> float | None:
    url = f"{NBP_BASE_URL}/{iso_day}/?format=json"
    request = Request(
        url,
        headers={"User-Agent": "crypto-tax-calculator/1.0"},
        method="GET",
    )
    http_request_counter[0] += 1
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS, context=ssl_context) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    except (
        URLError,
        HTTPException,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as error:
        raise RuntimeError(f"NBP request failed for {iso_day}: {error}") from error

    rates = payload.get("rates")
    if not rates or not isinstance(rates, list):
        return None
    first_rate = rates[0]
    if not isinstance(first_rate, dict):
        return None
    mid = first_rate.get("mid")
    if not isinstance(mid, (int, float)):
        return None
    return float(mid)


def resolve_eur_pln_mid_and_table_date(
    transaction_date: date,
    cache: dict[str, tuple[float, date]],
    http_request_counter: list[int],
    ssl_context: ssl.SSLContext,
) -> tuple[float, date]:
    candidate = first_nbp_candidate_date(transaction_date)
    for _ in range(MAX_NBP_ROLLBACK_DAYS):
        while is_weekend(candidate):
            candidate -= timedelta(days=1)
        iso_day = candidate.isoformat()
        if iso_day in cache:
            return cache[iso_day]

        mid = fetch_nbp_mid(iso_day, http_request_counter, ssl_context)
        if mid is not None:
            result = (mid, candidate)
            cache[iso_day] = result
            return result

        candidate = shift_nbp_candidate_back(candidate)

    raise RuntimeError(
        f"No NBP EUR/PLN rate after {MAX_NBP_ROLLBACK_DAYS} rollback days from {transaction_date}"
    )


def validate_fieldnames(fieldnames: list[str] | None) -> None:
    if not fieldnames:
        raise ValueError("CSV has no header row")
    missing = [name for name in REQUIRED_COLUMNS if name not in fieldnames]
    if missing:
        raise ValueError(f"CSV missing columns: {', '.join(missing)}")


def keep_row(row: dict[str, str]) -> bool:
    if str(row.get("type", "")).strip() != "trade":
        return False
    if str(row.get("subclass", "")).strip() != "fiat":
        return False
    return True


def build_processed_fieldnames(original: list[str]) -> list[str]:
    without_extra = [
        name
        for name in original
        if name not in ("rate", "rate_date") and name not in EXCLUDED_SOURCE_COLUMNS
    ]
    return [*without_extra, "rate", "rate_date"]


def preprocess_csv(
    input_path: Path,
    processed_output_path: Path,
    ssl_context: ssl.SSLContext,
    verbose: bool,
) -> list[dict[str, str]]:
    if not input_path.is_file():
        raise FileNotFoundError(f"File not found: {input_path}")

    http_request_counter = [0]
    rate_cache: dict[str, tuple[float, date]] = {}
    rows: list[dict[str, str]] = []

    with input_path.open(encoding="utf-8", newline="") as input_file:
        reader = csv.DictReader(input_file)
        validate_fieldnames(reader.fieldnames)
        fieldnames = build_processed_fieldnames(list(reader.fieldnames or []))

        for row in reader:
            if not keep_row(row):
                continue
            transaction_date = parse_transaction_date(str(row.get("time", "")))
            rate, rate_date = resolve_eur_pln_mid_and_table_date(
                transaction_date, rate_cache, http_request_counter, ssl_context
            )
            row["rate"] = str(rate)
            row["rate_date"] = rate_date.isoformat()
            rows.append(row)

    with processed_output_path.open("w", encoding="utf-8", newline="") as output_file:
        writer = csv.DictWriter(
            output_file,
            fieldnames=fieldnames,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)

    if verbose:
        print(
            f"NBP HTTP requests: {http_request_counter[0]}, cached dates: {len(rate_cache)}",
            file=sys.stderr,
        )
    return rows


def fmt_money(value: float) -> str:
    return f"{value:.2f}"


def fmt_rate(value: float) -> str:
    return f"{value:.2f}"


def round_pln_to_integer(value: float) -> int:
    rounded = Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(rounded)


def build_report_text(rows: list[dict[str, str]], tax_percent: float) -> str:
    if not rows:
        return "No rows to report.\n"

    buckets: dict[date, DayBucket] = {}
    for row in rows:
        trade_date = parse_transaction_date(str(row.get("time", "")))
        amount_eur = float(str(row.get("amount", "0")).strip() or 0)
        fee_eur = float(str(row.get("fee", "0")).strip() or 0)
        rate = float(str(row.get("rate", "0")).strip() or 0)
        rate_date_raw = str(row.get("rate_date", "")).strip()
        rate_date = datetime.strptime(rate_date_raw[:10], "%Y-%m-%d").date()
        asset = str(row.get("asset", "EUR")).strip() or "EUR"

        if trade_date not in buckets:
            buckets[trade_date] = DayBucket(trade_date=trade_date)
        buckets[trade_date].add_row(amount_eur, fee_eur, rate, rate_date, asset)

    ordered_dates = sorted(buckets.keys())
    lines: list[str] = []
    separator_major = "=" * 72
    separator_minor = "-" * 72
    lines.append(separator_major)

    total_amount_eur = 0.0
    total_fee_eur = 0.0
    total_amount_pln = 0.0
    total_fee_pln = 0.0
    first_asset = buckets[ordered_dates[0]].asset

    for index, trade_day in enumerate(ordered_dates):
        if 0 < index:
            lines.append(separator_minor)
        bucket = buckets[trade_day]
        if bucket.rate is None or bucket.rate_date is None:
            continue
        net_eur = bucket.sum_amount_eur - bucket.sum_fee_eur
        net_pln = bucket.sum_amount_pln - bucket.sum_fee_pln

        lines.append(f"RateDate: {bucket.rate_date.isoformat()}")
        lines.append(
            f"{bucket.asset} | TradeDate: {trade_day.isoformat()} | "
            f"Rate: {fmt_rate(bucket.rate)}"
        )
        lines.append(
            f"{bucket.asset} | Amount: {fmt_money(bucket.sum_amount_eur)} EUR | "
            f"{fmt_money(bucket.sum_amount_pln)} PLN"
        )
        lines.append(
            f"{bucket.asset} | Fees: {fmt_money(bucket.sum_fee_eur)} EUR | "
            f"{fmt_money(bucket.sum_fee_pln)} PLN"
        )
        lines.append(
            f"{bucket.asset} | Net: {fmt_money(net_eur)} EUR | "
            f"{fmt_money(net_pln)} PLN"
        )

        total_amount_eur += bucket.sum_amount_eur
        total_fee_eur += bucket.sum_fee_eur
        total_amount_pln += bucket.sum_amount_pln
        total_fee_pln += bucket.sum_fee_pln

    lines.append(separator_minor)
    lines.append("Total summary")
    total_net_eur = total_amount_eur - total_fee_eur
    total_net_pln = total_amount_pln - total_fee_pln
    tax_pln = round(total_net_pln * (tax_percent / 100.0), 2)
    final_net_pln = round(total_net_pln - tax_pln, 2)

    lines.append(
        f"{first_asset} | Amount: {fmt_money(total_amount_eur)} EUR | "
        f"{fmt_money(total_amount_pln)} PLN"
    )
    lines.append(
        f"{first_asset} | Fees: {fmt_money(total_fee_eur)} EUR | "
        f"{fmt_money(total_fee_pln)} PLN"
    )
    lines.append(
        f"{first_asset} | Net: {fmt_money(total_net_eur)} EUR | "
        f"{fmt_money(total_net_pln)} PLN"
    )
    lines.append(f"{first_asset} | Tax ({tax_percent:g}%): {fmt_money(tax_pln)} PLN")
    lines.append(f"{first_asset} | FinalNet: {fmt_money(final_net_pln)} PLN")

    pit_tax_integer_pln = round_pln_to_integer(tax_pln)
    lines.append(separator_minor)
    lines.append("PIT")
    lines.append(f"field 36: {fmt_money(total_amount_pln)} PLN")
    lines.append(f"field 37: {fmt_money(total_fee_pln)} PLN")
    lines.append(f"field 39: {fmt_money(total_net_pln)} PLN")
    lines.append(f"field 41: {fmt_money(total_net_pln)} PLN")
    lines.append(f"field 43: {fmt_money(tax_pln)} PLN")
    lines.append(f"field 45: {pit_tax_integer_pln} PLN")
    lines.append(f"field 51: {pit_tax_integer_pln} PLN")
    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    input_path = args.input_csv.resolve()
    processed_output_path = args.processed_output.resolve()
    report_output_path = args.report_output.resolve()
    ssl_context = build_ssl_context(args.insecure_skip_tls_verify)

    try:
        processed_rows = preprocess_csv(
            input_path, processed_output_path, ssl_context, args.verbose
        )
        report_text = build_report_text(processed_rows, args.tax_percent)
        report_output_path.write_text(report_text, encoding="utf-8")
    except (OSError, ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 1

    if args.stdout_report:
        sys.stdout.write(report_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
