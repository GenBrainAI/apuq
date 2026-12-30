"""Keep the hand-written HTTP Goal schema aligned with the domain record."""

from dataclasses import fields
from typing import get_type_hints

from apuq import model, schemas
from apuq.http import goal_out


def test_goal_response_schema_tracks_model_fields_and_types():
    expected = ["ref", *(field.name for field in fields(model.Goal))]
    assert list(schemas.Goal.model_fields) == expected
    types = get_type_hints(model.Goal)
    types["ref"] = get_type_hints(model.Goal.ref.fget)["return"]
    for name in expected:
        assert schemas.Goal.model_fields[name].annotation == types[name], name


def test_goal_response_schema_preserves_serialized_record():
    goal = model.Goal(queue="Q", id=1, goal="Check schema", owner="owner",
                      state="todo", acceptance=[{"check": "schema matches"}])
    body = goal_out(goal)
    response = schemas.Goal.model_validate(body)
    assert list(response.model_dump()) == list(body)
    assert response.model_dump(mode="json") == body
