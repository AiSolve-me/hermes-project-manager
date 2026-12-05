"""Loading the dashboard backend must create the schema on an empty database."""
import importlib.util
import os
import sqlite3
from pathlib import Path


def test_backend_load_creates_schema(tmp_path, monkeypatch):
    db_file = tmp_path / "fresh" / "project-manager.db"
    db_file.parent.mkdir(parents=True)  # an explicit override path is not created by the plugin
    monkeypatch.setenv("PROJECT_MANAGER_DB", str(db_file))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    for name in ("db", "models", "git_scanner", "cache", "docker_status"):
        import sys
        sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(
        "pm_plugin_api_under_test", Path(__file__).resolve().parent / "plugin_api.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with sqlite3.connect(f"file:{db_file}?mode=ro", uri=True) as conn:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    assert {"project_scans", "watch_paths"} <= names
