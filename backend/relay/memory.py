"""Immutable handoffs and deterministic decisions for a frozen candidate list."""
import json
import subprocess
from datetime import datetime, timezone
from uuid import uuid4

from .fixture import READABLE, digest, git


def now():
    return datetime.now(timezone.utc).isoformat()


def uid(prefix):
    return prefix + "-" + uuid4().hex


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def checkpoint(repo, revision, key, run_id, summary, paths):
    if not paths or any(path not in READABLE for path in paths):
        raise ValueError("Invalid checkpoint dependencies")
    note = dict(id=key, repo_id="relay-shop", source_run_id=run_id, source_commit=revision,
                source_branch="main", topic="auth.logout", summary=summary, parent_ids=[],
                author_role="author" if key == "M1" else "fixture", created_at=now(),
                dependencies=[{"path": path, "sha256": digest(git(repo, "show", revision + ":" + path))}
                              for path in sorted(set(paths))])
    return {**note, "content_digest": fingerprint(note)}


def decide(repo, target, notes, policy, excluded=None):
    if policy not in ("baseline", "exclude_one", "validated", "team_aware"):
        raise ValueError("Unknown handoff policy")
    if policy == "exclude_one" and excluded not in {n["id"] for n in notes}:
        raise ValueError("Unknown checkpoint")
    decisions = []
    accepted = []
    for note in notes:
        verdict, reason = "included", "Frozen handoff"
        if note["repo_id"] != "relay-shop" or note["topic"] != "auth.logout":
            verdict, reason = "foreign", "Outside repository or topic"
        elif policy == "exclude_one" and note["id"] == excluded:
            verdict, reason = "excluded", "Replay intervention"
        elif policy in ("validated", "team_aware"):
            verdict, reason = validate(repo, target, note)
        allowed = verdict in ("compatible", "included")
        decisions.append(dict(checkpoint=note["id"], decision=verdict, reason=reason, included=allowed))
        if allowed:
            accepted.append({"id": note["id"], "summary": note["summary"]})
        elif policy == "team_aware" and verdict == "changed":
            delta = team_changes(repo, note["source_commit"], target)
            commits = ", ".join(f"{c['commit'][:8]} ({c['author']}: {c['subject']})" for c in delta["commits"])
            accepted.append({
                "id": note["id"] + ":delta",
                "summary": f"Stale checkpoint {note['id']} ({reason}). Team changes since {note['source_commit'][:8]}: {commits or reason}. Inspect current files before editing.",
            })
    return accepted, decisions


def validate(repo, target, note):
    source = note["source_commit"]
    try:
        git(repo, "merge-base", "--is-ancestor", source, target)
        deps = note.get("dependencies")
        if not deps:
            return "unverified", "Missing dependency metadata"
        changes = []
        for dep in deps:
            path = dep.get("path")
            if path not in READABLE or digest(git(repo, "show", source + ":" + path)) != dep.get("sha256"):
                return "unverified", "Unverified source dependency"
            if not git(repo, "ls-tree", target, "--", path):
                changes.append(path + " deleted")
            elif digest(git(repo, "show", target + ":" + path)) != dep["sha256"]:
                changes.append(path + " changed")
        if changes:
            return "changed", ", ".join(changes)
        return "compatible", "Tracked files unchanged"
    except (subprocess.CalledProcessError, OSError):
        return "unverified", "Source history unavailable or divergent"


def team_checkpoint(repo, revision, author, role, topic, summary, paths, parent_id=None, key=None):
    if not paths or any(path not in READABLE for path in paths):
        raise ValueError("Invalid checkpoint dependencies")
    if not author or not role or not topic or not summary:
        raise ValueError("Author, role, topic, and summary are required")
    resolved = git(repo, "rev-parse", revision).decode().strip()
    note = dict(
        id=key or uid("mem"),
        parent_id=parent_id,
        author=author.strip(),
        role=role.strip(),
        topic=topic.strip(),
        repo_id="relay-shop",
        source_commit=resolved,
        summary=summary.strip(),
        created_at=now(),
        dependencies=[
            {"path": path, "sha256": digest(git(repo, "show", resolved + ":" + path))}
            for path in sorted(set(paths))
        ],
    )
    return {**note, "content_digest": fingerprint(note)}


def team_changes(repo, source_commit, target_commit):
    source = git(repo, "rev-parse", source_commit).decode().strip()
    target = git(repo, "rev-parse", target_commit).decode().strip()
    if source == target:
        return {"source": source, "target": target, "commits": [], "changed_files": []}
    log_out = git(repo, "log", "--reverse", "--format=%H%x1f%an%x1f%aI%x1f%s", f"{source}..{target}").decode()
    commits = []
    for line in log_out.splitlines():
        if not line.strip():
            continue
        sha, author, date, subject = line.split("\x1f", 3)
        diff_lines = git(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", sha).decode().splitlines()
        files = [{"status": parts[0], "path": parts[1]} for parts in (dl.split("\t", 1) for dl in diff_lines if "\t" in dl)]
        commits.append({"commit": sha, "author": author, "date": date, "subject": subject, "files": files})
    diff_all = git(repo, "diff", "--name-status", source, target).decode().splitlines()
    changed_files = [{"status": parts[0], "path": parts[1]} for parts in (dl.split("\t", 1) for dl in diff_all if "\t" in dl)]
    return {"source": source, "target": target, "commits": commits, "changed_files": changed_files}


def sync_team_memory(repo, target_commit, entries, topic=None):
    target = git(repo, "rev-parse", target_commit).decode().strip()
    filtered = [e for e in entries if not topic or e["topic"] == topic]
    children = {e["parent_id"]: e["id"] for e in filtered if e.get("parent_id")}
    active, stale, timeline = [], [], []
    for entry in filtered:
        verdict, reason = validate(repo, target, entry)
        superseded_by = children.get(entry["id"])
        if superseded_by and verdict == "compatible":
            status = "superseded"
            effective_reason = f"Superseded by {superseded_by}"
        elif superseded_by and verdict == "changed":
            status = "superseded"
            effective_reason = f"{reason}; superseded by {superseded_by}"
        else:
            status = "active" if verdict == "compatible" else verdict
            effective_reason = reason
        changes = team_changes(repo, entry["source_commit"], target) if verdict == "changed" else None
        record = {
            **entry,
            "status": status,
            "reason": effective_reason,
            "superseded_by": superseded_by,
            "changes": changes,
        }
        timeline.append(record)
        if status == "active":
            active.append(record)
        else:
            stale.append(record)
    return {"target_commit": target, "active": active, "stale": stale, "timeline": timeline}
