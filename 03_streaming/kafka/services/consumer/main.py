"""Consumer service: one worker (thread) per contract in a folder. See worker.py for what each does.

A worker that fails stops alone and the others go on. The container then turns unhealthy
(FAILED_FILE exists), because a container that is up with a stopped table looks fine. When every
worker has failed the service exits.

Usage: python main.py <folder with <system>/<database>/<table>.yml contracts>
Environment: KAFKA_BOOTSTRAP_SERVERS, SCHEMA_REGISTRY_URL, MYSQL_SINK_{HOST,PORT,USER,PASSWORD}
"""

import logging
import signal
import sys
import threading
from pathlib import Path

import pymysql
from confluent_kafka import KafkaException

from contract import ContractError, load_all
from worker import Worker

FAILED_FILE = Path("/tmp/failed")  # the healthcheck in docker-compose looks for it
log = logging.getLogger("consumer")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    FAILED_FILE.unlink(missing_ok=True)  # left by the previous run: a restart keeps the container's files

    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())

    contracts, errors = load_all(Path(sys.argv[1]))
    failed = dict(errors)  # contract name -> why it stopped
    lock = threading.Lock()

    def fail(name: str, reason) -> None:
        with lock:
            failed[name] = str(reason)
            FAILED_FILE.write_text("\n".join(f"{n}: {r}" for n, r in failed.items()) + "\n", encoding="utf-8")

    def work(contract) -> None:
        try:
            Worker(contract, stopping).run()
        except Exception as e:  # any failure must show, also one we didn't think of
            if stopping.is_set():
                return
            expected = isinstance(e, (ContractError, KafkaException, pymysql.Error))
            logging.getLogger(contract.name).error("STOPPED, the other tables go on: %s", e, exc_info=not expected)
            fail(contract.name, e)

    for name, reason in errors.items():
        logging.getLogger(name).error("NOT STARTED: %s", reason)
        fail(name, reason)

    workers = [threading.Thread(target=work, args=(c,), name=c.name) for c in contracts]
    for w in workers:
        w.start()
    log.info("%d contract(s) started, %d not started", len(contracts), len(errors))
    for w in workers:
        while w.is_alive():  # a join without a timeout would block the signal handlers
            w.join(timeout=1)

    if stopping.is_set():
        log.info("stopped")
        return 0
    log.error("every contract has stopped: %s", sorted(failed) or "no contracts found")
    return 1


if __name__ == "__main__":
    sys.exit(main())
