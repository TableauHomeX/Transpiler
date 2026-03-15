# TFL → Snowflake SQL Transpiler

Reads Tableau Prep Builder flow files (`.tfl`) and emits production-ready Snowflake SQL as a chain of CTEs ending in a `CREATE OR REPLACE VIEW`.

## Installation

```bash
pip install -e ".[dev]"
```

## Usage

### Single region

```bash
tfl-transpiler JobCosting_HA_New.tfl --regions Haller
```

### Multi-region (cross-region diff runs automatically)

```bash
tfl-transpiler \
    JobCosting_HA_New.tfl \
    JobCosting_NE_New.tfl \
    JobCosting_UNI_New.tfl \
    JobCosting_WE_New.tfl \
    --regions "Haller,New England,Long Island,New Jersey"
```

### Options

| Option | Default | Description |
|---|---|---|
| `--target-schema` | `S` | Schema prefix for source tables |
| `--regions` | auto-detect | Comma-separated region names |
| `--output-dir` | `./output` | Output directory |
| `--dialect` | `snowflake` | Target SQL dialect |
| `--drop-columns` | — | Columns to replace with NULL |
| `--no-confirm` | off | Skip bug confirmation prompt |

## Output Files

| File | Contents |
|---|---|
| `00_diff_report.md` | Cross-region differences and suspected bugs |
| `00_validation_report.md` | Post-generation validation results |
| `01_lookup_ctes.sql` | PROC_TECH, PROC_EMP, PROC_TAG_TYPES, PROC_PAYMENTS_AGG, PROC_PRICEBOOK_CATS, PROC_SKU |
| `02_jobs_cte.sql` | PROC_JOBS |
| `03_line_items_cte.sql` | PROC_LINE_ITEMS (UNION ALL of invoice/GPI/timesheet/return/PO branches) |
| `04_aggregation_cte.sql` | PROC_AGGREGATION (master join + computed columns) |
| `05_final_select.sql` | CREATE OR REPLACE VIEW with all CTEs |

## Deployment

Before running the generated SQL in Snowflake:

1. **Set the company session variable:**
   ```sql
   SET COMPANY_NAME = 'Haller';  -- or 'New England', 'Long Island', 'New Jersey'
   ```

2. **Replace the schema placeholder:**
   Find-and-replace `S.` with your actual schema, e.g.:
   ```
   PRECOG.HALLER_PROD_V2_SERVICE_TITAN_HALLER.
   ```

## Development

```bash
pip install -e ".[dev]"
pytest -v
```
