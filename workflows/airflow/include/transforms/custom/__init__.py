# include/transforms/custom/__init__.py
"""
Custom transforms, referenced from a pipeline config as custom.<module path>:

    transforms:
      - custom.amt.drop_test_accounts: {domain: example.com}

resolves to include/transforms/custom/amt/drop_test_accounts.py, which defines

    def transform(rows, **options):   # rows keyed by contract column names → rows
        ...

    def check(schema, **options):     # optional - validate options against the contract
        ...

Prefer a built-in (include/transforms/builtin.py) when one fits.
"""
