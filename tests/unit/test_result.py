from __future__ import annotations

import json

import pytest

from projectos.models.result import ResultStatus, parse_agent_result, result_json_schema


def test_parse_plain_and_fenced() -> None:
    obj = {"status": "success", "summary": "ok"}
    assert parse_agent_result(json.dumps(obj)).status == ResultStatus.SUCCESS
    text = "Here you go\n```json\n" + json.dumps(obj) + "\n```\nthanks"
    assert parse_agent_result(text).summary == "ok"
    assert parse_agent_result("prose " + json.dumps(obj)).summary == "ok"


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not json",
        '{"summary": "no status"}',
        '{"status": "done", "summary": "x"}',
        '{"status": "authentication_required", "summary": "x"}',
    ],
)
def test_invalid_output_never_success(payload: str) -> None:
    with pytest.raises(ValueError):
        parse_agent_result(payload)


def test_schema_is_strict() -> None:
    s = result_json_schema()
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(s["properties"])
    assert "authentication_required" not in s["properties"]["status"]["enum"]
