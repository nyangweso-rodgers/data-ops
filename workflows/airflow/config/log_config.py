# config/log_config.py
"""
Airflow logging config: Airflow's default config plus log levels for our code and
for chatty third-party libraries - the one place to tune logging.

Loaded by Airflow via AIRFLOW__LOGGING__LOGGING_CONFIG_CLASS=log_config.LOGGING_CONFIG
($AIRFLOW_HOME/config is on sys.path). Not to be confused with include/configs/ (pipelines).

Only LEVELS are set - no handlers. Module loggers (logging.getLogger(__name__) in
include/) propagate to the root logger, which Airflow points at the
task log during a task run; that keeps task logs in the UI, remote logging (S3 in
prod) and secret masking working. Adding handlers here would duplicate lines.

Levels (environment variables, default in brackets):
    DATAFLOW_LOG_LEVEL      include/ - connectors, transforms, utils       [INFO]
    THIRD_PARTY_LOG_LEVEL   urllib3, boto, google, clickhouse_connect  [WARNING]
"""

import os
from copy import deepcopy

from airflow.config_templates.airflow_local_settings import DEFAULT_LOGGING_CONFIG

DATAFLOW_LOG_LEVEL = os.getenv("DATAFLOW_LOG_LEVEL", "INFO").upper()
THIRD_PARTY_LOG_LEVEL = os.getenv("THIRD_PARTY_LOG_LEVEL", "WARNING").upper()

# Our package - top-level name, so every module logger below it inherits the level
DATAFLOW_LOGGERS = ("include",)

# Libraries the connectors use that log per request/batch at INFO or DEBUG
THIRD_PARTY_LOGGERS = (
    "urllib3",
    "botocore",
    "boto3",
    "s3transfer",
    "google",
    "google.auth",
    "google.cloud",
    "clickhouse_connect",
)

LOGGING_CONFIG = deepcopy(DEFAULT_LOGGING_CONFIG)
LOGGING_CONFIG["loggers"].update(
    {name: {"level": DATAFLOW_LOG_LEVEL, "propagate": True} for name in DATAFLOW_LOGGERS}
)
LOGGING_CONFIG["loggers"].update(
    {name: {"level": THIRD_PARTY_LOG_LEVEL, "propagate": True} for name in THIRD_PARTY_LOGGERS}
)
