"""The files that build, check, deploy and back up tradesignals."""

import re
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tradesignals.store import Store

ROOT = Path(__file__).parent.parent
SNAPSHOT = [sys.executable, str(ROOT / "scripts/db-snapshot.py")]


def _name(requirement: str) -> str:
    return re.split(r"[^A-Za-z0-9._-]", requirement)[0].lower().replace("_", "-")


@pytest.mark.parametrize("lock,extras", [("requirements.lock", ()), ("requirements-dev.lock", ("dev",))])
def test_lock_files_cover_every_declared_dependency(lock, extras):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wanted = list(project["dependencies"])
    for extra in ("alpaca", "console", "tui", *extras):
        wanted += project["optional-dependencies"][extra]
    text = (ROOT / lock).read_text()
    locked = {_name(line) for line in text.splitlines() if "==" in line}
    assert {_name(r) for r in wanted} <= locked, "run make lock"
    assert "/private/" not in text and "--hash=sha256:" in text


def test_both_lock_files_agree():
    def pins(name):
        lines = (ROOT / name).read_text().splitlines()
        return {line.rstrip(" \\") for line in lines if "==" in line}

    assert pins("requirements.lock") <= pins("requirements-dev.lock"), "run make lock"


def test_a_deliberate_stop_stays_stopped_on_the_vm():
    unit = (ROOT / "ansible/roles/tradesignals/templates/tradesignals.container.j2").read_text()
    assert re.findall(r"^Restart=(.+)$", unit, re.M) == ["on-failure"]


def test_the_vm_never_executes_orders():
    unit = (ROOT / "ansible/roles/tradesignals/templates/tradesignals.container.j2").read_text()
    directives = [line for line in unit.splitlines() if not line.startswith("#")]
    assert not any("--execute" in line for line in directives)


def test_workflow_actions_are_pinned_and_pull_requests_cannot_publish():
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        text = path.read_text()
        for ref in re.findall(r"uses: \S+@(\S+)", text):
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{path.name}: {ref} is not a commit"
        assert re.search(r"^permissions:\n  contents: read\n\n", text, re.M), path.name


def test_snapshot_of_a_database_in_use_is_complete(tmp_path):
    db, copy = tmp_path / "live.db", tmp_path / "copy.db"
    store = Store(db)  # stays open: the newest rows are only in the -wal file
    run_id = store.start_run(data="x", broker="", paper=None, execute=False, symbols=["A"], strategies=["s"])
    with copy.open("wb") as out:
        subprocess.run([*SNAPSHOT, str(db)], stdout=out, check=True)
    store.end_run(run_id)  # the source is still writable
    store.close()
    subprocess.run([*SNAPSHOT, "--check", str(copy)], check=True)
    con = sqlite3.connect(copy)
    assert con.execute("SELECT id FROM runs").fetchall() == [(run_id,)]
    con.close()
    assert not list(tmp_path.glob(".snapshot-*"))


def test_snapshot_of_a_stopped_engines_database(tmp_path):
    db = tmp_path / "stopped.db"
    Store(db).close()
    out = subprocess.run([*SNAPSHOT, str(db)], capture_output=True, check=True).stdout
    assert out.startswith(b"SQLite format 3")


def test_snapshot_refuses_a_missing_or_truncated_database(tmp_path):
    missing = subprocess.run([*SNAPSHOT, str(tmp_path / "no.db")], capture_output=True, text=True)
    assert missing.returncode == 1 and "check that" in missing.stderr and not missing.stdout
    (tmp_path / "cut.db").write_bytes(b"")
    assert subprocess.run([*SNAPSHOT, "--check", str(tmp_path / "cut.db")], capture_output=True).returncode == 1
