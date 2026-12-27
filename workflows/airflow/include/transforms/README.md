# Transforms

In-flight, row-level changes chosen **per route** (pipeline × table) in the pipeline config.
The code is shared here; the choice lives in the config. The same contract can be hashed on its way
to ClickHouse and left as-is on its way to BigQuery:

```yaml
# include/configs/mysql.yml
etl_amtdb_to_clickhouse:
  tables:
    - name: accounts
      schema_path: mysql/amt/accounts.yml
      transforms:
        - hash_columns: {columns: [email, phone]}

etl_amtdb_to_bigquery: # same contract, no transforms
  tables:
    - name: accounts
      schema_path: mysql/amt/accounts.yml
```

Transforms are for PII and junk rows. Business logic (joins, aggregates, derived columns) belongs in dbt.

## Rules

- Transforms run in the order listed, on rows keyed by **contract (source) column names**, before columns are renamed for the sink.
- A transform can change values or drop rows. It can't add columns, because the destination table comes from the contract. Built-ins never change a column's type.
- `transforms` is a list. When a table sets it, the table's list replaces the one in `defaults` (lists aren't merged). `transforms: []` turns them off for one table.
- Config loading (DAG parsing) checks names and options. Run time checks them again against the contract, before any connector opens.
- The incremental watermark is computed from the raw batch, so rows dropped by `filter_rows` still move the watermark forward.

## Built-ins

| Name | Options | Notes |
|---|---|---|
| `hash_columns` | `columns` (required), `salt_env` (default `PII_HASH_SALT`) | HMAC-SHA256 hex digest (64 chars). The same input always gives the same hash, so joins and dedup still work. Only string columns of length ≥ 64 or unbounded. Fails if the salt env var is unset. |
| `mask_columns` | `columns`, `keep_last` and `char` (all required, e.g. `keep_last: 4`, `char: "*"`) | Keeps the value's length: `0712345678` becomes `******5678`. Values no longer than `keep_last` are fully masked. String columns only. |
| `nullify_columns` | `columns` (required) | The column stays and the value becomes NULL. The column must be nullable in the contract. |
| `filter_rows` | `column` plus exactly one of `equals`, `not_equals`, `in`, `not_in`, `is_null: true`, `is_not_null: true` | Keeps the matching rows. |

NULL values stay NULL for `hash_columns` and `mask_columns`.

### Salt

`PII_HASH_SALT` is a secret. Set it in `.env` or a secrets backend, never in YAML. Changing it changes every hash, so old and new rows will no longer join. Use `salt_env` when one destination needs its own key.

### Filters and upserts

`filter_rows` only stops rows from being written. It doesn't delete rows already in the destination. If a row starts matching the filter after it was synced, the stale copy stays. Use `write_mode: replace`, or delete it downstream, when that matters.

## Custom transforms

For anything the built-ins can't do, add a module under `custom/` and reference it as `custom.<module path>`:

```yaml
transforms:
  - custom.amt.drop_test_accounts: {domain: example.com}
```

```python
# include/transforms/custom/amt/drop_test_accounts.py
def check(schema, domain):              # optional: runs at build time and rejects a bad config
    schema.source_column("email")

def transform(rows, domain):            # required: rows keyed by contract column names
    return [r for r in rows if not (r.get("email") or "").endswith("@" + domain)]
```

A missing module only logs a warning when configs load, so it doesn't break every DAG. The task fails when it runs.
