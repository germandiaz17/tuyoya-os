"""The OpenAPI contract is documented: every operation has a summary, a description and a tag."""

import json
from pathlib import Path

import pytest

from app.main import app

SCHEMA = app.openapi()
METHODS = {"get", "post", "put", "patch", "delete"}
OPERATIONS = [
    (method.upper(), path, op)
    for path, item in SCHEMA["paths"].items()
    for method, op in item.items()
    if method in METHODS
]
IDS = [f"{m} {p}" for m, p, _ in OPERATIONS]
DOCS_JSON = Path(__file__).parents[2] / "docs" / "openapi.json"


def test_every_operation_is_counted():
    assert len(OPERATIONS) == 53
    assert len(SCHEMA["paths"]) == 48


@pytest.mark.parametrize(("method", "path", "op"), OPERATIONS, ids=IDS)
def test_operation_has_summary_description_and_declared_tag(method, path, op):
    declared = {t["name"] for t in SCHEMA["tags"]}
    assert op.get("summary", "").strip(), f"{method} {path}: no summary"
    assert len(op["summary"].split()) <= 8, f"{method} {path}: summary over 8 words"
    assert op.get("description", "").strip(), f"{method} {path}: no description"
    assert op.get("tags"), f"{method} {path}: no tag"
    assert set(op["tags"]) <= declared, f"{method} {path}: undeclared tag {op['tags']}"


def test_title_and_tags():
    assert SCHEMA["info"]["title"] == "TuyOS API"
    assert [t["name"] for t in SCHEMA["tags"]] == [
        "webhooks", "auth", "orders", "conversations", "push", "sweeps", "stock", "metrics",
        "carriers", "system", "board", "integrations", "demo", "health",
    ]  # fmt: skip


def test_demo_routes_document_the_404_outside_demo():
    demo_ops = [(m, p, op) for m, p, op in OPERATIONS if p.startswith("/api/demo/")]
    assert demo_ops
    for method, path, op in demo_ops:
        assert "404" in op["responses"], f"{method} {path} does not document 404"


def test_docs_openapi_json_is_up_to_date():
    expected = json.dumps(SCHEMA, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    assert DOCS_JSON.read_text(encoding="utf-8") == expected, (
        "docs/openapi.json is stale: run `python ../scripts/export_openapi.py > "
        "../docs/openapi.json` from backend/"
    )
