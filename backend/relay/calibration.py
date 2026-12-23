"""Exercise the evaluator only with code emitted by the trusted operation builder."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

from .fixture import TEMPLATES, checkout, git, prepare, read_source


OPERATIONS = {"clear_client": "client.token = None", "invalidate_session": "store.invalidate(client.token)"}


def apply_operations(tree, operations, expected_hash):
    source = read_source(tree, "shop/logout.py")
    if source["sha256"] != expected_hash:
        raise ValueError("Logout base digest changed")
    if not 1 <= len(operations) <= 4 or any(op not in OPERATIONS for op in operations):
        raise ValueError("Unsupported logout operations")
    body = "".join("    " + OPERATIONS[op] + "\n" for op in operations)
    (tree / "shop/logout.py").write_bytes(("def logout(client, store):\n" + body).encode())


def evaluate(tree, server, public_only=False, timeout=20):
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "TEMP", "TMP", "PATH", "WINDIR") if key in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONPATH=str(tree),
               RELAY_SUITE="server" if server else "client")
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "report.xml"
        config = Path(directory) / "pytest.ini"
        config.write_text("[pytest]\n", encoding="ascii")
        suites = ["tests/test_public.py"]
        if not public_only:
            suites.append(str(TEMPLATES / "protected/check_logout.py"))
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               "-c", str(config), *suites, "--junitxml", str(report)], cwd=tree, env=env,
                              capture_output=True, timeout=timeout)
        if proc.returncode not in (0, 1):
            raise RuntimeError("Evaluator failed to complete (exit %d)" % proc.returncode)
        cases = {}
        for item in ET.parse(report).iter("testcase"):
            state = next((tag for tag in ("error", "failure", "skipped") if item.find(tag) is not None), "passed")
            cases[item.attrib["name"]] = state
        if not public_only:
            cases["scope"] = ("passed" if git(tree, "status", "--porcelain").decode().splitlines()
                              == [" M shop/logout.py"] else "failure")
        return cases


def calibrate(repo):
    refs = prepare(repo)
    results = []
    for tag, ops in [("A", ["clear_client"]), ("B", ["clear_client"]),
                     ("B", ["invalidate_session", "clear_client"]), ("C", ["clear_client"])]:
        with checkout(repo, refs[tag]) as tree:
            apply_operations(tree, ops, read_source(tree, "shop/logout.py")["sha256"])
            cases = evaluate(tree, tag == "B")
            failures = {name for name, status in cases.items() if status in ("error", "failure")}
            expected = {"test_session[original-invalidated]"} if tag == "B" and len(ops) == 1 else set()
            if failures != expected or len(cases) != 6:
                raise RuntimeError(f"Calibration mismatch at {tag}: {cases}")
            results.append({"revision": tag, "commit": refs[tag], "operations": ops, "checks": cases})
    return results
