"""Credential containers used by tests must stay opaque in captured locals."""


class Secret(str):
    def __repr__(self):
        return '<synthetic credential redacted>'


class Credentials(dict):
    def __repr__(self):
        return '<credential mapping redacted>'


class OpaqueList(list):
    def __repr__(self):
        return '<response list redacted>'


def _opaque(value):
    if isinstance(value, dict):
        return Credentials({_opaque(key): _opaque(item) for key, item in value.items()})
    if isinstance(value, list):
        return OpaqueList(_opaque(item) for item in value)
    if isinstance(value, str):
        return Secret(value)
    return value


def response_json(response):
    """Parse once; neither decoder frames nor decoded rows enter diagnostics."""
    try:
        return _opaque(response.json())
    except (ValueError, RecursionError):
        pass
    # Outside the handler: no retained exception or decoder traceback context.
    raise AssertionError('response JSON decode failed')
