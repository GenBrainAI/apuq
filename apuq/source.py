"""Immutable input-row metadata bounds shared by the API, core and CLI."""
import json
from .errors import InvalidGoal
from .conversations import encodable

MAX_SOURCE_KEYS = 64
MAX_SOURCE_BYTES = 16 * 1024


def validate_source(value):
    if value is None:
        return
    if (not isinstance(value, dict) or len(value) > MAX_SOURCE_KEYS
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items())):
        raise InvalidGoal('source requires at most 64 string keys and string values')
    encodable(value, 'source')
    if len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > MAX_SOURCE_BYTES:
        raise InvalidGoal('source exceeds 16 KiB')
