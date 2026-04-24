# crypto_trade_totals.py

Python script for aggregating crypto trade ledger rows and converting totals to PLN using NBP rates.

## What the script does

1. Parses a CSV ledger file.
2. Filters rows where `type == trade`.
3. Excludes assets from `EXCLUDED_ASSETS` (currently `BTC`).
4. Groups values by `asset`.
5. Calculates:
   - total `amount`
   - total `fees`/`fee`
   - net amount (`amount - fees`)
6. Converts values to PLN using NBP API:
   - reference date = previous calendar day of trade date
   - if no rate exists for that day, fallback to earlier days (up to 10 days)
7. Prints:
   - grouped log by trade date + rate date + rate
   - final report by asset with `Tax (19%)` and `FinalNet`

## Tax logic

- `Tax (19%) = Net PLN * 0.19`
- `FinalNet = Net PLN - Tax`

All intermediate calculations use exact `Decimal` values.  
Rounding to 2 decimal places is applied only when printing output.

## Requirements

- Python 3.9+ (recommended 3.11+)
- Internet access to NBP API: `https://api.nbp.pl`

## CSV requirements

Required columns:

- `type`
- `asset`
- `amount`
- date column (default: `date`, configurable with `--date-column`)
- fee column: either `fee` or `fees`

Date column supports ISO-like formats (date and datetime forms used in exchange exports).

## Usage

### Basic

```bash
python crypto_trade_totals.py --input "path/to/file.csv" --date-column time
```

### Final report only (without grouped log)

```bash
python crypto_trade_totals.py --input "path/to/file.csv" --date-column time --no-grouped-log
```

### Example for current dataset

```bash
python crypto_trade_totals.py --input "resources/ledger_input.csv" --date-column time
```

## Output structure

Grouped log section:

- `Asset | TradeDate | RateDate | Rate`
- `Amount`
- `Fees`
- `Net`

Final report section:

- `Amount`
- `Fees`
- `Net`
- `Tax (19%)`
- `FinalNet`

Values are printed side by side in asset currency and PLN.

## Notes

- If a currency is not available in NBP API, PLN fields for that asset become `N/A`.
- For `PLN` asset, conversion rate is treated as `1`.
- NBP API SSL issues on some systems are handled with a fallback request path implemented in the script.

## Unified single-script workflow

Use `scripts/preprocess_ledger.py` to run the full pipeline in one command:

1. Read raw ledger CSV.
2. Keep only rows where `type == trade` and `subclass == fiat`.
3. Fetch/cached NBP EUR/PLN rate for the previous business day.
4. Save processed CSV with `rate` and `rate_date`.
5. Generate grouped daily report with totals, `Tax (19%)`, and `FinalNet`.

### Run with defaults

```bash
python scripts/preprocess_ledger.py
```

Defaults:

- input: first `*.csv` file from `resources/` (or `resources/ledger_input.csv` if present)
- processed CSV: `resources/ledgers_processed.csv`
- report: `resources/daily_report.txt`

### Run with explicit outputs + print report

```bash
python scripts/preprocess_ledger.py \
  --processed-output resources/ledgers_processed.csv \
  --report-output resources/daily_report.txt \
  --stdout-report \
  --verbose
```

### Optional flags

- `--tax-percent <value>` - tax percent for report (default `19`)
- `--insecure-skip-tls-verify` - disable TLS verification only if SSL fails
