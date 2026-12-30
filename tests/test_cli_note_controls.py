"""note() progress lines cannot control a terminal or forge extra stderr lines (task-10a11935)."""
import pytest

from apuq.cli.out import note
from test_goal_source_batch import ok


@pytest.mark.parametrize('value,safe', [
    ('a\x1b[31mb', 'a?[31mb'),                       # ESC (CSI introducer)
    ('a\rerror: forged', 'a?error: forged'),           # CR rewrites the line
    ('a\nerror: forged', 'a?error: forged'),           # LF forges a second line
    ('a\x9b31mb', 'a?31mb'),                           # 8-bit C1 CSI
    ('a\u202eb', 'a?b'),                                 # RIGHT-TO-LEFT OVERRIDE
    ('t\x07\t\x7f\x85\u2028', 't?????'),
])
def test_note_neutralises_controls(capsys, value, safe):
    note('created queue ' + value)
    captured = capsys.readouterr()
    ok(captured.out == '')
    ok(captured.err == 'created queue ' + safe + '\n')


def test_note_redacts_then_neutralises():
    marker = 'SYNTHETIC_' * 8
    import io, contextlib
    stream = io.StringIO()
    with contextlib.redirect_stderr(stream):
        note('token ' + marker + '\x1b\n')
    ok(stream.getvalue() == 'token [redacted]??\n')


@pytest.mark.parametrize('text', [
    '',
    'no queues',
    'created queue pq with protocol goal',
    'added 3 goals to stocks',
    'printable café /path --flag "quoted" \'single\'',
])
def test_note_plain_text_unchanged(capsys, text):
    # Known-negative: printable text passes through byte for byte.
    note(text)
    ok(capsys.readouterr().err == text + '\n')
