# include/transforms/__init__.py
"""
In-flight transforms - chosen per route in the pipeline config, code shared here.

    tables:
      - name: accounts
        transforms:                       # applied in order, on rows keyed by contract (source) names
          - hash_columns: {columns: [email, phone]}
          - filter_rows: {column: isTest, equals: 0}
          - custom.amt.drop_test_accounts # include/transforms/custom/amt/drop_test_accounts.py

The same contract can be hashed on its way to ClickHouse and left as-is on its
way to BigQuery: transforms belong to the route (pipeline × table), never to
the schema. Only light, row-level work belongs here (PII, junk rows) - business
logic goes to dbt. See README.md.
"""

from include.transforms.pipeline import (
    TransformError,
    TransformPipeline,
    build,
    check,
    custom_module_path,
    is_custom,
    parse_entries,
)

__all__ = ["TransformError", "TransformPipeline", "build", "check", "custom_module_path", "is_custom",
           "parse_entries"]
