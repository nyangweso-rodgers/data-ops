# include/adapters/__init__.py
"""
What runs the core - one module per caller:

    airflow.py   Airflow: Connections, the sync task body, DAG docs

Not to be confused with connectors/: connectors are what the core *calls* (databases,
APIs, warehouses); adapters are what *call* the core (orchestrators, a CLI). A new way of
running syncs - e.g. a CLI for one-off backfills - goes here, next to airflow.py.
"""
