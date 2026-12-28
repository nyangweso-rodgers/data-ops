# include/connectors/s3/client.py
"""
S3 connectivity (boto3) - also any S3-compatible store (MinIO, R2) via endpoint_url.

Connection: an Airflow aws connection. login = access key id, password = secret
key (both optional - boto3's default chain is used otherwise, e.g. an IAM role).
extra: region_name, endpoint_url, aws_session_token, bucket.

Naming: endpoint database = bucket (defaults to extra.bucket), and the object
prefix is <schema>/<table> (schema optional) - e.g. sink schema: raw/amt,
destination_table: accounts → s3://<bucket>/raw/amt/accounts/.
"""

from typing import Any, Dict, Iterator, Optional, Tuple

from include.connectors.base import ConnectorValidationError, ConnParams, Endpoint


def connect(conn: ConnParams):
    import boto3  # Lazy: only tasks that use S3 need the driver
    from botocore.config import Config

    extra = conn.extra
    session = boto3.session.Session(
        aws_access_key_id=conn.login or extra.get("aws_access_key_id"),
        aws_secret_access_key=conn.password or extra.get("aws_secret_access_key"),
        aws_session_token=extra.get("aws_session_token"),
        region_name=extra.get("region_name"),
    )
    return session.client(
        "s3",
        endpoint_url=extra.get("endpoint_url") or None,
        config=Config(retries={"max_attempts": 5, "mode": "standard"}),
    )


def location(conn: ConnParams, endpoint: Endpoint) -> Tuple[str, str]:
    """(bucket, prefix) - prefix has no leading slash and ends with '/' so 'orders' never matches 'orders_old/'"""
    bucket = endpoint.database or conn.extra.get("bucket") or conn.database
    if not bucket:
        raise ConnectorValidationError(
            "S3: no bucket - set `database` on the source/sink or extra.bucket on the connection")
    parts = [p.strip("/") for p in (endpoint.schema, endpoint.table) if p and p.strip("/")]
    if not parts:
        raise ConnectorValidationError("S3: empty object prefix")
    return bucket, "/".join(parts) + "/"


def list_objects(client, bucket: str, prefix: str) -> Iterator[Dict[str, Any]]:
    """Every object under the prefix ({Key, LastModified, Size, ...}), skipping folder markers"""
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents") or []:
            if not obj["Key"].endswith("/"):
                yield obj


def file_format(options: Dict[str, Any], key: Optional[str] = None) -> str:
    fmt = options.get("format")
    if fmt not in FORMATS:
        where = f" (object {key})" if key else ""
        raise ConnectorValidationError(f"S3: options.format must be one of {sorted(FORMATS)}, got {fmt!r}{where}")
    return fmt


FORMATS = {"jsonl", "json", "csv", "parquet"}
