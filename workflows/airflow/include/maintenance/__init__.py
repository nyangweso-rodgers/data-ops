# include/maintenance/__init__.py
"""
Housekeeping for the Airflow deployment itself - orchestrator-agnostic logic, run by
the DAGs in dags/maintenance/:

    logs.py   cleanup_logs() - keep the local logs folder bounded by age and size
"""
