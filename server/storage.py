"""Durable presenter and invitation records for a single server process."""
from contextlib import closing
import json
import os
import sqlite3


class IdentityStore:
    def __init__(self, directory):
        self.path = directory / "identity.sqlite3"
        descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version, = db.execute("PRAGMA user_version").fetchone()
            if version == 0:
                db.execute("CREATE TABLE devices (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
                db.execute("CREATE TABLE enrollments (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
                for table in ("devices", "enrollments"):
                    legacy = directory / f"{table}.json"
                    if legacy.exists():
                        self._insert(db, table, json.loads(legacy.read_text()))
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError(f"Unsupported identity database version {version}")

    @staticmethod
    def _insert(db, table, records):
        db.executemany(f"INSERT INTO {table} VALUES (?, ?)",
                       ((key, json.dumps(record)) for key, record in records.items()))

    def load(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple({key: json.loads(value) for key, value in db.execute(f"SELECT id, record FROM {table}")}
                         for table in ("devices", "enrollments"))

    def save(self, *, devices=None, enrollments=None):
        # A redemption replaces both record sets in the same transaction. The
        # caller updates its in-memory state only after this commit succeeds.
        with closing(sqlite3.connect(self.path)) as db, db:
            for table, records in (("devices", devices), ("enrollments", enrollments)):
                if records is not None:
                    db.execute(f"DELETE FROM {table}")
                    self._insert(db, table, records)
