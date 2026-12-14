import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from core.services import search


@pytest.mark.asyncio
async def test_natural_query_becomes_validated_filters(monkeypatch):
    raw = {"kind":"search", "terms":["документ"], "statuses":[], "due_from":None,
           "due_before":None, "overdue":True, "without_deadline":False}
    generate = AsyncMock(return_value=json.dumps(raw))
    monkeypatch.setattr(search, "generate_json", generate)
    now = datetime(2026, 12, 14, 18, tzinfo=ZoneInfo("Europe/Moscow"))
    filters = await search.parse_search(SimpleNamespace(), now, "Europe/Moscow", "покажи просроченные задачи про документы")
    assert filters.overdue and filters.terms == ["документ"]
    payload = generate.await_args.args[1]
    assert payload["contents"][0]["parts"][0]["text"] == "покажи просроченные задачи про документы"
    assert now.isoformat() in payload["systemInstruction"]["parts"][0]["text"]
    assert "Europe/Moscow" in payload["systemInstruction"]["parts"][0]["text"]


@pytest.mark.parametrize("patch", [
    {"statuses":["DROP TABLE tasks"]},
    {"sql":"SELECT * FROM users"},
    {"terms":[""]},
    {"without_deadline":True, "overdue":True},
    {"due_from":"2026-12-15T00:00:00Z", "due_before":"2026-12-14T00:00:00Z"},
    {"due_from":"2026-12-15T00:00:00"},
])
def test_invalid_search_filters_are_rejected(patch):
    raw = {"kind":"search", "terms":[], "statuses":[], "due_from":None,
           "due_before":None, "overdue":False, "without_deadline":False}
    with pytest.raises(ValidationError):
        search.SearchFilters.model_validate_json(json.dumps({**raw, **patch}))
