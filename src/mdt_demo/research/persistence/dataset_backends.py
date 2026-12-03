"""MongoDB/SQLite storage and indexed queries for the dataset registry."""
import json
import re

from pymongo.errors import DuplicateKeyError

from ..dataset_metadata import ARRAY_DIMENSIONS, DIMENSIONS
from .dataset_registry import BATCH_FIELDS, DatasetRegistry, public_record, required
from .mongo import checked, storage_errors


class MongoDatasetRegistry(DatasetRegistry):
    def __init__(self, store):
        self.store = store
        self.records = store.database.datasets
        for field in DIMENSIONS:
            self.records.create_index([(f"metadata.{field}", 1), ("_id", 1)])
        self.records.create_index([("metadata.dataset_type", 1), ("metadata.lifecycle", 1), ("_id", 1)])
        self.records.create_index([("metadata.name", 1), ("_id", 1)])
        self.records.create_index([("updated_at", 1), ("_id", 1)])
        for field in ("artifact_sha256", "dataset_id"):
            store.database.import_batches.create_index([(f"document.{field}", 1), ("_id", 1)])

    @storage_errors
    def _transaction(self, callback, *, write=False):
        try:
            return self.store._transaction(callback)
        except DuplicateKeyError:
            # A concurrent first insert can surface as E11000 instead of a transient
            # transaction error. Re-read the winner and apply normal replay semantics.
            if not write:
                raise
            return self.store._transaction(callback)

    def _find(self, dataset_id, tx):
        return self.records.find_one({"_id": dataset_id}, session=tx)

    def _save(self, record, tx, *, create):
        checked(record)
        if create:
            self.records.insert_one(record, session=tx)
        else:
            self.records.replace_one({"_id": record["_id"]}, record, session=tx)

    def _delete(self, dataset_id, tx):
        self.records.delete_one({"_id": dataset_id}, session=tx)

    @staticmethod
    def _filter(query):
        match = {f"metadata.{k}": v for k, v in query.dimensions().items()}
        if query.q:
            match["search_text"] = {"$regex": re.escape(query.q.casefold())}
        return match

    def page(self, query):
        match = self._filter(query)
        field = {"name": "metadata.name", "dataset_id": "_id", "updated_at": "updated_at"}[query.sort]
        direction = 1 if query.order == "asc" else -1
        sort = [(field, direction)] if field == "_id" else [(field, direction), ("_id", direction)]

        def read(tx):
            rows = self.records.find(match, session=tx).sort(sort).skip(query.offset).limit(query.limit)
            return {"items": [public_record(row) for row in rows], "total": self.records.count_documents(match, session=tx),
                    "offset": query.offset, "limit": query.limit}
        return self._transaction(read)

    def export_metadata(self):
        def read(tx):
            rows = self.records.find({}, {"_id": 0, "metadata": 1}, session=tx).sort("_id", 1)
            return [row["metadata"] for row in rows]
        return self._transaction(read)

    @storage_errors
    def stats(self, query):
        facets = {"total": [{"$count": "n"}]}
        for field in DIMENSIONS:
            path = f"$metadata.{field}"
            facets[field] = ([{"$unwind": path}] if field in ARRAY_DIMENSIONS else []) + [
                {"$group": {"_id": path, "n": {"$sum": 1}}}]
        result = next(self.records.aggregate([{"$match": self._filter(query)}, {"$facet": facets}]))
        return {"total": next((r["n"] for r in result["total"]), 0),
                "counts": {k: {r["_id"]: r["n"] for r in result[k]} for k in DIMENSIONS}}

    def batches(self, dataset_id, offset, limit):
        def read(tx):
            metadata = required(self._find(dataset_id, tx))["metadata"]
            digests = [f["sha256"] for f in metadata["files"]]
            match = {"$or": [{"document.artifact_sha256": {"$in": digests}}, {"document.dataset_id": dataset_id}]}
            rows = self.store.database.import_batches.find(match, {f"document.{k}": 1 for k in BATCH_FIELDS},
                                                            session=tx).sort("_id", 1).skip(offset).limit(limit)
            return [row["document"] for row in rows]
        return self._transaction(read)


def metadata_field(field):
    return f"json_extract(metadata,'$.{field}')"


def sqlite_record(row):
    return {"_id": row["dataset_id"], "metadata": json.loads(row["metadata"]), "search_text": row["search_text"],
            **{k: row[k] for k in ("revision", "created_at", "updated_at")}}


class SQLiteDatasetRegistry(DatasetRegistry):
    def __init__(self, db, lock):
        self.db, self.lock = db, lock
        db.executescript("""
            CREATE TABLE IF NOT EXISTS datasets (
                dataset_id TEXT PRIMARY KEY NOT NULL, revision INTEGER NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, metadata TEXT NOT NULL, search_text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS datasets_updated ON datasets(updated_at, dataset_id);
            CREATE INDEX IF NOT EXISTS datasets_type_lifecycle ON datasets(
                json_extract(metadata,'$.dataset_type'),json_extract(metadata,'$.lifecycle'),dataset_id);
        """)
        for field in ("name", "source_nature", "lifecycle"):
            db.execute(f"CREATE INDEX IF NOT EXISTS datasets_{field} ON datasets({metadata_field(field)},dataset_id)")
        for field in ("artifact_sha256", "dataset_id"):
            db.execute(f"CREATE INDEX IF NOT EXISTS batches_{field} ON import_batches(json_extract(document,'$.{field}'),batch_id)")

    def _transaction(self, callback, *, write=False):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            return callback(self.db)

    def _find(self, dataset_id, tx):
        row = tx.execute("SELECT * FROM datasets WHERE dataset_id=?", (dataset_id,)).fetchone()
        return sqlite_record(row) if row else None

    def _save(self, record, tx, *, create):
        checked(record)
        values = (record["revision"], record["created_at"], record["updated_at"],
                  json.dumps(record["metadata"], ensure_ascii=False), record["search_text"], record["_id"])
        if create:
            tx.execute("INSERT INTO datasets(revision,created_at,updated_at,metadata,search_text,dataset_id) VALUES(?,?,?,?,?,?)", values)
        else:
            tx.execute("UPDATE datasets SET revision=?,created_at=?,updated_at=?,metadata=?,search_text=? WHERE dataset_id=?", values)

    def _delete(self, dataset_id, tx):
        tx.execute("DELETE FROM datasets WHERE dataset_id=?", (dataset_id,))

    @staticmethod
    def _filter(query):
        clauses, args = [], []
        for field, value in query.dimensions().items():
            if field in ARRAY_DIMENSIONS:
                clauses.append(f"EXISTS (SELECT 1 FROM json_each(metadata,'$.{field}') WHERE value=?)")
            else:
                clauses.append(metadata_field(field) + "=?")
            args.append(value)
        if query.q:
            clauses.append("instr(search_text,?) > 0")
            args.append(query.q.casefold())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, args

    def page(self, query):
        where, args = self._filter(query)
        field = {"name": metadata_field("name"), "dataset_id": "dataset_id", "updated_at": "updated_at"}[query.sort]
        direction = "ASC" if query.order == "asc" else "DESC"
        order = f"{field} {direction}" + (f", dataset_id {direction}" if field != "dataset_id" else "")

        def read(tx):
            total = tx.execute("SELECT count(*) FROM datasets" + where, args).fetchone()[0]
            rows = tx.execute(f"SELECT * FROM datasets{where} ORDER BY {order} LIMIT ? OFFSET ?", [*args, query.limit, query.offset])
            return {"items": [public_record(sqlite_record(r)) for r in rows], "total": total, "offset": query.offset, "limit": query.limit}
        return self._transaction(read)

    def export_metadata(self):
        with self.lock:
            rows = self.db.execute("SELECT metadata FROM datasets ORDER BY dataset_id")
            return [json.loads(row[0]) for row in rows]

    def stats(self, query):
        where, args = self._filter(query)

        def read(tx):
            total = tx.execute("SELECT count(*) FROM datasets" + where, args).fetchone()[0]
            counts = {}
            for field in DIMENSIONS:
                source = f"(SELECT metadata FROM datasets{where}) AS filtered"
                if field in ARRAY_DIMENSIONS:
                    value, source = "items.value", source + f", json_each(filtered.metadata,'$.{field}') AS items"
                else:
                    value = metadata_field(field)
                counts[field] = dict(tx.execute(f"SELECT {value},count(*) FROM {source} GROUP BY 1", args))
            return {"total": total, "counts": counts}
        return self._transaction(read)

    def batches(self, dataset_id, offset, limit):
        def read(tx):
            metadata = required(self._find(dataset_id, tx))["metadata"]
            hashes = [f["sha256"] for f in metadata["files"]]
            rows = tx.execute("""
                SELECT document FROM import_batches WHERE json_extract(document,'$.dataset_id')=?
                OR json_extract(document,'$.artifact_sha256') IN (SELECT value FROM json_each(?))
                ORDER BY batch_id LIMIT ? OFFSET ?
            """, (dataset_id, json.dumps(hashes), limit, offset))
            return [{k: doc[k] for k in BATCH_FIELDS if k in doc} for (raw,) in rows for doc in [json.loads(raw)]]
        return self._transaction(read)
