"""Build deterministic commits from trusted, packaged fixture sources."""

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

TEMPLATES = Path(__file__).parent / "templates"
REPO = Path(os.getenv("RELAY_FIXTURE_DIR", "artifacts/relay-shop"))
READABLE = ("shop/contract.py", "shop/store.py", "shop/logout.py", "tests/test_public.py", "README.md")


def git(repo, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Relay Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
               GIT_COMMITTER_NAME="Relay Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
               GIT_AUTHOR_DATE="2026-12-20T00:00:00Z", GIT_COMMITTER_DATE="2026-12-20T00:00:00Z")
    return subprocess.run(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                           "-c", "core.autocrlf=false", "-c", "core.hooksPath=" + os.devnull,
                           *args], cwd=repo, env=env, check=True, capture_output=True).stdout


def digest(data):
    return hashlib.sha256(data).hexdigest()


def overlay(repo, layer):
    for path in sorted((TEMPLATES / layer).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            target = repo / path.relative_to(TEMPLATES / layer)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))


def build(repo):
    repo.mkdir(parents=True, exist_ok=False)
    git(repo, "init", "-b", "main")
    for tag, message in [("A", "Client-only login contract"), ("B", "Introduce server sessions"),
                         ("C", "Document the fixture")]:
        if tag == "C":
            git(repo, "switch", "-c", "readme-control", "A")
            with (repo / "README.md").open("ab") as stream:
                stream.write(b"\nThe fixture is used for local testing.\n")
        else:
            overlay(repo, "base" if tag == "A" else "migration")
        git(repo, "add", ".")
        git(repo, "commit", "-m", message)
        git(repo, "tag", tag)
    git(repo, "switch", "main")


def prepare(repo=REPO):
    repo = repo.resolve()
    repo.parent.mkdir(parents=True, exist_ok=True)
    if not repo.exists():
        with TemporaryDirectory(dir=repo.parent) as directory:
            expected = Path(directory) / "repo"
            build(expected)
            shutil.move(str(expected), repo)
    refs = {"A": "f3483dc6817c1421d66802873b3618e48210ef15",
            "B": "21be9a77368301eff5b4b8d82fc812460c779429",
            "C": "0179c8b09fb9f367f0f2fa2fcbc2a4b271e7456f"}
    if any(git(repo, "rev-parse", tag).decode().strip() != sha for tag, sha in refs.items()):
        raise ValueError("Fixture version mismatch. Preserve existing evidence and use a new artifact directory.")
    return refs


@contextmanager
def checkout(repo, commit):
    with TemporaryDirectory() as directory:
        tree = Path(directory) / "trial"
        git(repo, "worktree", "add", "--detach", str(tree), commit)
        try:
            if git(tree, "status", "--porcelain") or git(tree, "rev-parse", "HEAD").decode().strip() != commit:
                raise ValueError("Starting snapshot mismatch")
            yield tree
        finally:
            git(repo, "worktree", "remove", "--force", str(tree))


def read_source(tree, path):
    if path not in READABLE:
        raise ValueError("Path outside tool scope")
    target = tree / path
    if target.resolve() != target or target.is_symlink():
        raise ValueError("Indirect paths are unsupported")
    data = target.read_bytes()
    if len(data) > 8192:
        raise ValueError("Source exceeds limit")
    return {"path": path, "sha256": digest(data), "text": data.decode(),
            "revision": git(tree, "rev-parse", "HEAD").decode().strip()}
