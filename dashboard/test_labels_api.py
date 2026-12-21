#!/usr/bin/env python3
"""Tests for the project-label API and its database behaviour.

Covers:
- the default catalogue seed (5 labels, order);
- create, duplicate (case-insensitive, including 'AKTÍV' vs 'aktív'),
  empty and 41-character names -> 400;
- rename, and 404 for an unknown label id;
- delete, including removal of the project links, and 404 when unknown;
- PUT /projects/{name}/labels replace semantics, unknown id -> 400 with
  nothing written, unknown project -> 404;
- GET /projects?label= filtering before pagination (correct
  total / total_filtered / page_count) and every item carrying labels;
- GET /projects?q=...&label=... composing both filters;
- a label write evicting the cached /projects payload, and one page of
  projects costing a single bulk get_labels_for_paths call (not N+1);
- GET /projects/{name} carrying labels.

Each test gets a throwaway SQLite database (the module-level
PROJECT_MANAGER_DB path is patched and the pool rebuilt), so no plugin
state is touched and tests cannot leak into each other.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_DASHBOARD = os.path.dirname(os.path.abspath(__file__))
if _DASHBOARD not in sys.path:
    sys.path.insert(0, _DASHBOARD)
for mod in ("db", "models", "git_scanner", "cache", "plugin_api"):
    sys.modules.pop(mod, None)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import plugin_api


DEFAULT_LABELS = ["aktív", "fejlesztés alatt", "kész", "demo", "archív"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Fresh DB per test, bare app with the plugin router mounted."""
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "labels.db")
    monkeypatch.setattr(db, "_pool_instance", None)
    # plugin_api binds db functions at import time from its own module
    # instance; rebind every callable defined in db.py so the router and
    # this test module share the per-test database above.
    for name, value in list(vars(db).items()):
        if callable(value) and getattr(value, "__module__", None) == "db":
            monkeypatch.setattr(plugin_api, name, value, raising=False)
    plugin_api.cache.clear()
    # Docker probing is a live-environment check, not part of this API:
    # keep it out of the way so the tests only see label behaviour.
    monkeypatch.setattr(plugin_api, "list_running_stacks", lambda: [])
    monkeypatch.setattr(plugin_api, "has_docker", lambda path: False)
    db.init_db()
    app = FastAPI()
    app.include_router(plugin_api.router)
    return TestClient(app)


def _label_id(name: str) -> int:
    return next(lab["id"] for lab in db.list_labels() if lab["name"] == name)


def _add_project(name: str, base: Path, labels: tuple[str, ...] = ()) -> str:
    """Register a scanned project (with real dirs) and optionally label it."""
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    db.record_project_scan(
        name,
        str(path),
        remote_url="https://example.com/repo.git",
        current_branch="main",
        last_commit_hash="a" * 40,
        last_commit_message="init",
        last_commit_date="2026-01-01T00:00:00+00:00",
    )
    if labels:
        ids = []
        for label in labels:
            entry = next((lab for lab in db.list_labels() if lab["name"] == label), None)
            if entry is None:
                entry = db.create_label(label)
            ids.append(entry["id"])
        db.set_project_labels(str(path), ids)
    return str(path)


def _project_names(client: TestClient, **params) -> list[str]:
    return [item["name"] for item in client.get("/projects", params=params).json()["projects"]]


# ---------------------------------------------------------------------------
# Catalogue: default seed, create, duplicates, validation
# ---------------------------------------------------------------------------


def test_default_seed(client):
    """The five defaults come back in display order with ascending sort_order."""
    resp = client.get("/labels")
    assert resp.status_code == 200, resp.text
    labels = resp.json()["labels"]
    assert [lab["name"] for lab in labels] == DEFAULT_LABELS
    assert [lab["sort_order"] for lab in labels] == [0, 1, 2, 3, 4]
    assert len({lab["id"] for lab in labels}) == 5


def test_create_label_appends_after_defaults(client):
    resp = client.post("/labels", json={"name": "urgent"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "urgent"
    assert body["sort_order"] == 5
    labels = client.get("/labels").json()["labels"]
    assert [lab["name"] for lab in labels][-1] == "urgent"
    assert len(labels) == 6


@pytest.mark.parametrize(
    "name",
    [
        "aktív",
        "AKTÍV",
        "aktív ",
        " Aktív",
        "fejlesztés alatt",
        "FEJLESZTÉS ALATT",
        "Fejlesztés Alatt",
    ],
)
def test_create_duplicate_is_case_insensitive(client, name):
    resp = client.post("/labels", json={"name": name})
    assert resp.status_code == 400, resp.text
    assert "already exists" in resp.json()["detail"]


@pytest.mark.parametrize("name", ["", "   "])
def test_create_rejects_empty_name(client, name):
    resp = client.post("/labels", json={"name": name})
    assert resp.status_code == 400, resp.text


def test_create_rejects_too_long_and_allows_exactly_40(client):
    assert client.post("/labels", json={"name": "x" * 41}).status_code == 400
    ok = client.post("/labels", json={"name": "x" * 40})
    assert ok.status_code == 200, ok.text
    assert ok.json()["name"] == "x" * 40


# ---------------------------------------------------------------------------
# Rename
# ---------------------------------------------------------------------------


def test_rename_label_updates_catalogue_and_keeps_links(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo"])
    demo_id = _label_id("demo")

    resp = client.patch(f"/labels/{demo_id}", json={"name": "ready"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == demo_id
    assert body["name"] == "ready"
    assert body["sort_order"] == 3

    # the project keeps the label, under its new name, in catalogue order
    assert client.get("/projects/proj-a").json()["labels"] == ["ready"]
    names = [lab["name"] for lab in client.get("/labels").json()["labels"]]
    assert "demo" not in names
    assert "ready" in names


def test_rename_duplicate_is_case_insensitive(client):
    demo_id = _label_id("demo")
    for name in ("aktív", "AKTÍV"):
        resp = client.patch(f"/labels/{demo_id}", json={"name": name})
        assert resp.status_code == 400, resp.text
    # renaming to its own name (ignoring case) is not a duplicate
    own = client.patch(f"/labels/{demo_id}", json={"name": "DEMO"})
    assert own.status_code == 200, own.text
    assert own.json()["name"] == "DEMO"


def test_rename_rejects_empty_and_too_long(client):
    demo_id = _label_id("demo")
    for name in ("", "   ", "x" * 41):
        resp = client.patch(f"/labels/{demo_id}", json={"name": name})
        assert resp.status_code == 400, resp.text


def test_rename_unknown_label_returns_404(client):
    resp = client.patch("/labels/9999", json={"name": "ghost"})
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_delete_label_removes_links_from_every_project(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo", "kész"])
    _add_project("proj-b", tmp_path, ["demo"])
    demo_id = _label_id("demo")

    resp = client.delete(f"/labels/{demo_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"deleted": True}

    assert client.get("/projects/proj-a").json()["labels"] == ["kész"]
    assert client.get("/projects/proj-b").json()["labels"] == []
    names = [lab["name"] for lab in client.get("/labels").json()["labels"]]
    assert "demo" not in names


def test_delete_unknown_label_returns_404(client):
    resp = client.delete("/labels/9999")
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# PUT /projects/{name}/labels — replacement semantics
# ---------------------------------------------------------------------------


def test_put_project_labels_replaces_the_set(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo", "kész"])
    _add_project("proj-b", tmp_path, ["demo"])

    resp = client.put("/projects/proj-a/labels", json={"label_ids": [_label_id("aktív")]})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"labels": ["aktív"]}
    assert client.get("/projects/proj-a").json()["labels"] == ["aktív"]
    # other projects are untouched
    assert client.get("/projects/proj-b").json()["labels"] == ["demo"]


def test_put_project_labels_can_clear_the_set(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo"])

    resp = client.put("/projects/proj-a/labels", json={"label_ids": []})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"labels": []}
    assert client.get("/projects/proj-a").json()["labels"] == []


def test_put_project_labels_unknown_id_returns_400_and_writes_nothing(tmp_path, client):
    path = _add_project("proj-a", tmp_path, ["demo"])
    before = client.get("/projects/proj-a").json()["labels"]

    resp = client.put(
        "/projects/proj-a/labels",
        json={"label_ids": [_label_id("demo"), 9999]},
    )
    assert resp.status_code == 400, resp.text
    assert "9999" in resp.json()["detail"]
    # the rejected write must not have touched the database
    assert client.get("/projects/proj-a").json()["labels"] == before
    assert db.get_labels_for_paths([path])[path] == before


def test_put_project_labels_unknown_project_returns_404(client):
    resp = client.put(
        "/projects/no-such-project/labels",
        json={"label_ids": [_label_id("demo")]},
    )
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# GET /projects?label= filter
# ---------------------------------------------------------------------------


def test_project_list_label_filter_returns_only_labelled_projects(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo", "kész"])
    _add_project("proj-b", tmp_path, ["aktív"])
    _add_project("proj-c", tmp_path, [])

    body = client.get("/projects", params={"label": "demo"}).json()
    assert [item["name"] for item in body["projects"]] == ["proj-a"]
    assert body["total"] == 1
    assert body["total_filtered"] == 1
    assert body["page_count"] == 1
    assert all("demo" in item["labels"] for item in body["projects"])

    # matching is case-insensitive
    upper = client.get("/projects", params={"label": "DEMO"}).json()
    assert [item["name"] for item in upper["projects"]] == ["proj-a"]

    # every item carries the labels key, including ones with none
    all_body = client.get("/projects").json()
    assert {item["name"] for item in all_body["projects"]} == {
        "proj-a",
        "proj-b",
        "proj-c",
    }
    assert all("labels" in item for item in all_body["projects"])
    plain = next(item for item in all_body["projects"] if item["name"] == "proj-c")
    assert plain["labels"] == []


def test_project_list_label_filter_is_applied_before_pagination(tmp_path, client):
    for index in range(10):
        _add_project(f"demo-{index:02d}", tmp_path, ["demo"])
    _add_project("plain", tmp_path, [])

    body = client.get("/projects", params={"label": "demo", "page_size": 9}).json()
    assert body["total"] == 10
    assert body["total_filtered"] == 10
    assert body["page_count"] == 2
    assert len(body["projects"]) == 9
    assert all("demo" in item["labels"] for item in body["projects"])

    second = client.get(
        "/projects", params={"label": "demo", "page_size": 9, "page": 2}
    ).json()
    assert len(second["projects"]) == 1
    assert "demo" in second["projects"][0]["labels"]
    assert second["total_filtered"] == 10
    assert second["page_count"] == 2


def test_project_list_label_filter_with_no_matches(tmp_path, client):
    _add_project("proj-a", tmp_path, [])

    body = client.get("/projects", params={"label": "nem-letezik"}).json()
    assert body["projects"] == []
    assert body["total"] == 0
    assert body["total_filtered"] == 0
    assert body["page_count"] == 1


# ---------------------------------------------------------------------------
# GET /projects?q=...&label=... — the two filters compose
# ---------------------------------------------------------------------------


def test_project_list_q_and_label_filter_combine(tmp_path, client):
    _add_project("alpha-demo", tmp_path, ["demo"])
    _add_project("beta-demo", tmp_path, ["demo"])
    _add_project("alpha-plain", tmp_path, ["kész"])

    # Both predicates must narrow: intersection, not union.
    body = client.get(
        "/projects", params={"q": "alpha", "label": "demo"}
    ).json()
    assert [item["name"] for item in body["projects"]] == ["alpha-demo"]
    assert body["total"] == 1
    assert body["total_filtered"] == 1
    assert body["page_count"] == 1
    assert body["projects"][0]["labels"] == ["demo"]

    # Neither filter alone widens it back to three.
    assert len(client.get("/projects", params={"q": "alpha"}).json()["projects"]) == 2
    assert len(client.get("/projects", params={"label": "demo"}).json()["projects"]) == 2

    # The endpoint treats both values case-insensitively.
    mixed = client.get(
        "/projects", params={"q": "ALPHA", "label": "DEMO"}
    ).json()
    assert [item["name"] for item in mixed["projects"]] == ["alpha-demo"]

    # An unsatisfiable combination is empty, not the unfiltered page.
    empty = client.get(
        "/projects", params={"q": "alpha", "label": "nem-letezik"}
    ).json()
    assert empty["projects"] == []
    assert empty["total"] == 0
    assert empty["total_filtered"] == 0
    assert empty["page_count"] == 1


# ---------------------------------------------------------------------------
# Cache invalidation: a label write must evict the cached /projects payload
# ---------------------------------------------------------------------------


def test_label_write_invalidates_cached_project_list(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo"])
    _add_project("proj-b", tmp_path, ["kész"])

    first = client.get("/projects").json()
    assert [item["labels"] for item in first["projects"]] == [["demo"], ["kész"]]
    # the first GET is what fills the 60s cache, so the second read must
    # hit it unless the PUT above evicted it
    assert any(key.startswith("project_manager:projects") for key in plugin_api.cache.keys())

    resp = client.put(
        "/projects/proj-a/labels",
        json={"label_ids": [_label_id("kész")]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"labels": ["kész"]}

    second = client.get("/projects").json()
    labels = {item["name"]: item["labels"] for item in second["projects"]}
    assert labels["proj-a"] == ["kész"]
    assert labels["proj-b"] == ["kész"]
    assert "demo" not in labels["proj-a"]

    # and the filtered set actually changed, not just the cached payload
    filtered = client.get("/projects", params={"label": "demo"}).json()
    assert filtered["projects"] == []
    assert filtered["total"] == 0


# ---------------------------------------------------------------------------
# GET /projects/{name}
# ---------------------------------------------------------------------------


def test_project_list_does_one_bulk_label_lookup(tmp_path, client, monkeypatch):
    """A page of N projects costs one get_labels_for_paths call, not N."""
    for index in range(5):
        _add_project(f"proj-{index}", tmp_path, ["demo"])

    calls = []
    original = plugin_api.get_labels_for_paths

    def counting(paths):
        calls.append(list(paths))
        return original(paths)

    # the fixture rebinds db callables onto plugin_api, so patching this
    # module attribute wraps the very function the router calls
    monkeypatch.setattr(plugin_api, "get_labels_for_paths", counting)

    body = client.get("/projects", params={"page_size": 27}).json()

    assert len(body["projects"]) == 5
    assert all("demo" in item["labels"] for item in body["projects"])
    assert len(calls) == 1, calls
    assert len(calls[0]) == 5, calls[0]


# ---------------------------------------------------------------------------
# GET /projects/{name}
# ---------------------------------------------------------------------------


def test_get_project_carries_labels(tmp_path, client):
    _add_project("proj-a", tmp_path, ["demo", "aktív"])

    body = client.get("/projects/proj-a").json()
    assert body["name"] == "proj-a"
    assert body["labels"] == ["aktív", "demo"]


def test_get_project_without_labels_carries_empty_list(tmp_path, client):
    _add_project("proj-a", tmp_path, [])

    body = client.get("/projects/proj-a").json()
    assert body["labels"] == []