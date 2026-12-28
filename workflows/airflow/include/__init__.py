# include/__init__.py
"""
Orchestrator-agnostic ELT core, plus the adapters that run it.

    adapters/     what runs the core - airflow.py: Connections → ConnParams, the task body, DAG docs
    ─────────────────────────────────────────────────────────────── (only adapters/ imports Airflow)
    sync/         run one TableSpec end to end; watermark state
    loaders/      configs → TableSpec / DagSpec, contracts → TableSchema (all validation)
    transforms/   row-level transforms (PII, filters)
    connectors/   one package per system: client / extract / load
    mappers/      source type → destination type tables
    maintenance/  housekeeping for the deployment itself (log cleanup)
    models/       the shapes that cross layers: SourceColumn, TargetColumn, Contract, TableSchema, Row
    parsers/      contract type name → parsed value, for the sources that send JSON / text

    configs/  schemas/  sql/   data, not code: pipeline YAML, source contracts, queries

Rules:
    Only adapters/ imports Airflow, and only dags/ imports adapters/.
    Nothing imports sync/ but the adapters - it is the top of the core.
    models/ is the shared vocabulary and imports nothing else from include/: every layer may
    import it. loaders/ builds those models; connectors/, transforms/ and mappers/ never import loaders/.
    parsers/ imports nothing from include/: connectors/ and mappers/ import it.
"""
