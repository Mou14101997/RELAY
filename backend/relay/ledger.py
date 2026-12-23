import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .memory import now, uid


DDL = """
CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id),
 parent TEXT REFERENCES runs(id), policy TEXT NOT NULL, excluded TEXT, status TEXT NOT NULL,
 created TEXT NOT NULL, ended TEXT, outcome TEXT, result TEXT NOT NULL DEFAULT '{}', request_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS events(run TEXT NOT NULL REFERENCES runs(id), sequence INTEGER NOT NULL,
 kind TEXT NOT NULL, time TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(run,sequence));
CREATE TABLE IF NOT EXISTS checkpoints(id TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_memory(
 id TEXT PRIMARY KEY,
 parent_id TEXT REFERENCES team_memory(id),
 author TEXT NOT NULL,
 role TEXT NOT NULL,
 topic TEXT NOT NULL,
 repo_id TEXT NOT NULL,
 source_commit TEXT NOT NULL,
 summary TEXT NOT NULL,
 dependencies TEXT NOT NULL,
 created TEXT NOT NULL,
 content_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS charges(
 id TEXT PRIMARY KEY,
 reserved INTEGER NOT NULL,
 actual INTEGER,
 status TEXT NOT NULL DEFAULT 'reserved'
);
PRAGMA user_version=2;
"""


class Ledger:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv("RELAY_DB", "artifacts/relay.sqlite"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript(DDL)
            cols = {r[1] for r in db.execute("PRAGMA table_info(charges)").fetchall()}
            if "status" not in cols:
                db.execute("ALTER TABLE charges ADD COLUMN status TEXT NOT NULL DEFAULT 'settled'")
                db.execute("UPDATE charges SET status='reserved' WHERE actual IS NULL")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def notes(self):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT record FROM checkpoints ORDER BY id")]

    def save_notes(self, notes):
        with self.db() as db:
            db.executemany("INSERT INTO checkpoints VALUES (?,?)", [(n["id"], json.dumps(n)) for n in notes])

    def create(self, manifest, policy, excluded=None, parent=None, key=None, group=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if key:
                row = db.execute("SELECT * FROM runs WHERE request_key=?", (key,)).fetchone()
                if row:
                    if (row["parent"], row["policy"], row["excluded"], self.manifest(row["group_id"])) != (
                            parent, policy, excluded, manifest):
                        raise ValueError("Idempotency key already used for different inputs")
                    return row["id"], False
            if not group:
                group = uid("group")
                db.execute("INSERT INTO groups VALUES (?,?)", (group, json.dumps(manifest)))
            elif self.manifest(group) != manifest:
                raise ValueError("Frozen group inputs differ")
            run = uid("run")
            db.execute("""INSERT INTO runs(id,group_id,parent,policy,excluded,status,created,request_key)
                          VALUES (?,?,?,?,?,'queued',?,?)""", (run, group, parent, policy, excluded, now(), key))
            return run, True

    def manifest(self, group):
        with self.db() as db:
            row = db.execute("SELECT manifest FROM groups WHERE id=?", (group,)).fetchone()
            if not row:
                raise KeyError(group)
            return json.loads(row[0])

    def run(self, run):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            if not row:
                raise KeyError(run)
            return {**dict(row), "result": json.loads(row["result"]), "manifest": self.manifest(row["group_id"])}

    def list(self, group=None):
        with self.db() as db:
            sql = """SELECT r.id,r.group_id,r.parent,r.policy,r.excluded,r.status,r.created,r.ended,r.outcome,r.result,g.manifest
                     FROM runs r JOIN groups g ON g.id=r.group_id"""
            rows = db.execute(sql + (" WHERE r.group_id=?" if group else "") + " ORDER BY r.created DESC",
                              (group,) if group else ())
            out = []
            for r in rows:
                m = json.loads(r["manifest"])
                lim = m.get("limits", {})
                if m.get("mode") == "calibration":
                    series = "calibration"
                elif m.get("mode") == "preparation":
                    series = "preparation"
                elif m.get("series_id"):
                    series = m["series_id"]
                elif lim.get("implementer") == 6:
                    series = "exploratory"
                else:
                    series = "uniform_v2"
                res = json.loads(r["result"])
                out.append({
                    "id": r["id"], "group_id": r["group_id"], "parent": r["parent"],
                    "policy": r["policy"], "excluded": r["excluded"], "status": r["status"],
                    "created": r["created"], "ended": r["ended"], "outcome": r["outcome"],
                    "scenario": m.get("scenario"), "mode": m.get("mode"),
                    "series": series, "code_hash": (m.get("code_hash") or "")[:10],
                    "reason": res.get("reason"),
                })
            return out

    def spend_summary(self):
        with self.db() as db:
            row = db.execute(
                """SELECT
                    COALESCE(SUM(CASE WHEN actual IS NOT NULL THEN actual ELSE 0 END), 0) AS settled,
                    COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END), 0) AS reserved_open,
                    COALESCE(SUM(CASE WHEN status='usage_unknown' THEN 1 ELSE 0 END), 0) AS unknown_count
                   FROM charges"""
            ).fetchone()
            return dict(row)

    def event(self, run, kind, **data):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            seq = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run=?", (run,)).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?,?,?,?,?)", (run, seq, kind, now(), json.dumps(data)))
            return seq

    def events(self, run, after=0):
        with self.db() as db:
            return [{**dict(r), "data": json.loads(r["data"])} for r in db.execute(
                "SELECT sequence,kind,time,data FROM events WHERE run=? AND sequence>? ORDER BY sequence", (run,after))]

    def status(self, run, status, outcome=None, **result):
        terminal = status in ("complete", "failed", "timed_out", "cancelled")
        with self.db() as db:
            changed = db.execute("""UPDATE runs SET status=?, outcome=?, result=?, ended=? WHERE id=?
                                 AND ended IS NULL""", (status, outcome, json.dumps(result), now() if terminal else None, run))
            if not changed.rowcount:
                raise ValueError("Run is already terminal")

    def reserve(self, request, maximum, limit):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            spent = db.execute("SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM charges").fetchone()[0]
            if spent + maximum > limit:
                raise ValueError("Configured spend limit reached")
            db.execute("INSERT INTO charges(id,reserved,actual,status) VALUES (?,?,NULL,'reserved')", (request, maximum))

    def release(self, request):
        with self.db() as db:
            db.execute("DELETE FROM charges WHERE id=? AND actual IS NULL AND status='reserved'", (request,))

    def mark_unknown(self, request):
        with self.db() as db:
            db.execute("UPDATE charges SET status='usage_unknown' WHERE id=? AND actual IS NULL", (request,))

    def settle(self, request, actual):
        with self.db() as db:
            cur = db.execute("UPDATE charges SET actual=?, status='settled' WHERE id=? AND actual IS NULL", (actual, request))
            return cur.rowcount > 0

    def save_team_memory(self, entry):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if entry.get("parent_id"):
                parent = db.execute("SELECT 1 FROM team_memory WHERE id=?", (entry["parent_id"],)).fetchone()
                if not parent:
                    raise KeyError(entry["parent_id"])
            db.execute(
                """INSERT INTO team_memory(id,parent_id,author,role,topic,repo_id,source_commit,summary,dependencies,created,content_digest)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    entry["id"],
                    entry.get("parent_id"),
                    entry["author"],
                    entry["role"],
                    entry["topic"],
                    entry["repo_id"],
                    entry["source_commit"],
                    entry["summary"],
                    json.dumps(entry["dependencies"]),
                    entry["created_at"],
                    entry["content_digest"],
                ),
            )
            return entry["id"]

    def list_team_memory(self, topic=None, repo_id=None):
        clauses, params = [], []
        if topic:
            clauses.append("topic=?")
            params.append(topic)
        if repo_id:
            clauses.append("repo_id=?")
            params.append(repo_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db() as db:
            rows = db.execute(f"SELECT * FROM team_memory{where} ORDER BY created ASC", params).fetchall()
            return [
                {
                    "id": r["id"],
                    "parent_id": r["parent_id"],
                    "author": r["author"],
                    "role": r["role"],
                    "topic": r["topic"],
                    "repo_id": r["repo_id"],
                    "source_commit": r["source_commit"],
                    "summary": r["summary"],
                    "dependencies": json.loads(r["dependencies"]),
                    "created_at": r["created"],
                    "content_digest": r["content_digest"],
                }
                for r in rows
            ]

    def get_team_memory(self, memory_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM team_memory WHERE id=?", (memory_id,)).fetchone()
            if not row:
                raise KeyError(memory_id)
            return {
                "id": row["id"],
                "parent_id": row["parent_id"],
                "author": row["author"],
                "role": row["role"],
                "topic": row["topic"],
                "repo_id": row["repo_id"],
                "source_commit": row["source_commit"],
                "summary": row["summary"],
                "dependencies": json.loads(row["dependencies"]),
                "created_at": row["created"],
                "content_digest": row["content_digest"],
            }
