"""MySQL side: create the table from the contract, check an existing one, write batches."""

import logging
import threading

import pymysql

from contract import Contract, ContractError

# Text keys compare exactly. MySQL's default collation ignores case and accents, so the keys
# "abc" and "ABC" would overwrite each other's row.
KEY_COLLATION = "utf8mb4_0900_bin"


class MySQLSink:
    def __init__(self, contract: Contract, stopping: threading.Event, **login):
        self.contract = contract
        self.stopping = stopping
        self.log = logging.getLogger(contract.name)
        self.login = login
        self.db = None
        names = [c.name for c in contract.columns]
        key = contract.key.name
        self.target = f"`{contract.database}`.`{contract.table}`"
        updates = [n for n in names if n != key] or [key]
        self.upsert_sql = (
            f"INSERT INTO {self.target} ({', '.join(f'`{n}`' for n in names)}) "
            f"VALUES ({', '.join(['%s'] * len(names))}) "
            f"ON DUPLICATE KEY UPDATE {', '.join(f'`{n}` = VALUES(`{n}`)' for n in updates)}"
        )
        self.delete_sql = f"DELETE FROM {self.target} WHERE `{key}` = %s"

    def _connect(self):
        if self.db is None:
            self.db = pymysql.connect(
                **self.login, charset="utf8mb4", connect_timeout=10, read_timeout=60, write_timeout=60,
                init_command="SET SESSION sql_mode = CONCAT(@@sql_mode, ',STRICT_ALL_TABLES')",  # refuse, never truncate
            )
        return self.db

    def close(self) -> None:
        if self.db is not None:
            try:
                self.db.close()
            except pymysql.Error:
                pass  # already gone
            self.db = None

    def _retry(self, work):
        """Run work(cursor) in one transaction; try again, on a new connection, when MySQL is unreachable"""
        attempts = self.contract.write_attempts
        for attempt in range(1, attempts + 1):
            try:
                db = self._connect()
                with db.cursor() as cur:
                    result = work(cur)
                db.commit()
                return result
            except (pymysql.OperationalError, pymysql.InterfaceError) as e:
                self.close()  # drops the open transaction
                if attempt == attempts or self.stopping.is_set():
                    raise
                wait = 2 ** (attempt - 1)
                self.log.warning("MySQL: %s - attempt %d of %d, next in %d s", e, attempt, attempts, wait)
                self.stopping.wait(wait)

    def _ddl(self, column) -> str:
        collate = f" COLLATE {KEY_COLLATION}" if column == self.contract.key else ""
        return f"`{column.name}` {column.type}{collate} {'NULL' if column.nullable else 'NOT NULL'}"

    def prepare(self) -> None:
        self._retry(self._prepare)

    def _prepare(self, cur) -> None:
        c = self.contract
        cur.execute(
            "SELECT column_name, column_type, column_key, collation_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position", (c.database, c.table))
        table = {name: (type_ if isinstance(type_, str) else type_.decode(), key, collation)
                 for name, type_, key, collation in cur.fetchall()}
        if not table:
            cur.execute(f"CREATE TABLE {self.target} ({', '.join(map(self._ddl, c.columns))}, "
                        f"PRIMARY KEY (`{c.key.name}`)) DEFAULT CHARSET = utf8mb4")
            self.log.info("created %s", self.target)
            return

        problems = [f"{x.name} is {table[x.name][0]} in the table, {x.type} in the contract"
                    for x in c.columns if x.name in table and table[x.name][0] != x.type]
        if extra := [n for n in table if n not in {x.name for x in c.columns}]:
            problems.append(f"the table has columns the contract doesn't: {extra}")
        if [n for n, t in table.items() if t[1] == "PRI"] != [c.key.name]:
            problems.append(f"the primary key isn't {c.key.name}")
        elif table[c.key.name][2] != KEY_COLLATION:
            problems.append(f"the key's collation is {table[c.key.name][2]}, not {KEY_COLLATION}")
        new = [x for x in c.columns if x.name not in table]
        problems += [f"new column {x.name} must be nullable: existing rows have no value for it" for x in new if not x.nullable]
        if problems:
            raise ContractError(f"{self.target} doesn't match the contract, nothing was changed: " + "; ".join(problems))
        for x in new:
            cur.execute(f"ALTER TABLE {self.target} ADD COLUMN {self._ddl(x)}")
            self.log.warning("added column %s: rows already in the table keep NULL until their next message", x.name)

    def write(self, rows: list[tuple], deleted_keys: list[str]) -> None:
        def work(cur):
            if rows:
                cur.executemany(self.upsert_sql, rows)
            if deleted_keys:
                cur.executemany(self.delete_sql, [(k,) for k in deleted_keys])

        self._retry(work)
