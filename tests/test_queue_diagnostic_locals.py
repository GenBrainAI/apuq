"""Forced failures in live queue tests must keep bearer values out of tracebacks."""
import traceback

import httpx
import pytest
from fastapi.testclient import TestClient

import test_list_queues as listing
import test_queue_protocol as protocol
import test_queue_protocol_authorization as authorization

MARKER = 'synthetic-queue-bearer-' + 'Z' * 64


def failure_report(call):
    try:
        call()
    except Exception as error:
        assert error.__context__ is None
        # Exclude only this capture harness; retain every live called frame.
        return ''.join(traceback.TracebackException(type(error), error,
            error.__traceback__.tb_next, capture_locals=True).format())
    raise AssertionError('forced failure did not reach the live test')


def test_protocol_failure_hides_headers_and_raw_body(tmp_path, monkeypatch):
    monkeypatch.setattr(protocol.secrets, 'token_urlsafe', lambda size: MARKER)
    monkeypatch.setattr(TestClient, 'post', lambda *a, **k: httpx.Response(500, text=MARKER))
    report = failure_report(lambda: protocol.test_create_refuses_unknown_and_mixed(tmp_path))
    assert 'AssertionError' in report
    assert MARKER not in report, 'protocol failure printed a synthetic bearer'


@pytest.mark.parametrize('site', ['authorization', 'listing', 'issued'])
def test_queue_failures_hide_credential_locals(site, tmp_path, monkeypatch):
    # Distinct synthetic identities still require distinct token digests.
    serial = iter(range(20))
    monkeypatch.setattr(protocol.secrets, 'token_urlsafe', lambda size: MARKER + str(next(serial)))
    fixture = (authorization.api if site == 'authorization' else listing.directory).__wrapped__(tmp_path)
    value = next(fixture)
    client = value[0]
    try:
        if site == 'authorization':
            monkeypatch.setattr(client, 'post', lambda *a, **k: httpx.Response(500, text=MARKER))
            report = failure_report(lambda: authorization.test_named_owner_write_check_precedes_protocol(value))
        elif site == 'listing':
            monkeypatch.setattr(client, 'get', lambda *a, **k: httpx.Response(500, text=MARKER))
            report = failure_report(lambda: listing.listed(client, value[1]['owner-a']))
        else:
            def refused(*args, **kwargs):
                raise RuntimeError('forced listing failure after credential issuance')
            monkeypatch.setattr(listing, 'listed', refused)
            report = failure_report(lambda: listing.test_list_queues_scoped_identity_and_revocation(value))
        assert 'Error' in report
        assert MARKER not in report, 'queue failure printed a synthetic bearer'
    finally:
        fixture.close()


def test_capture_instrument_detects_raw_credential_control():
    def raw():
        headers = {'Authorization': 'Bearer ' + MARKER}
        raise RuntimeError('control')
    assert MARKER in failure_report(raw)

@pytest.mark.parametrize('site', ['protocol', 'authorization', 'listing', 'issued', 'scoped'])
@pytest.mark.parametrize('mode', ['malformed', 'later', 'nested-650', 'nested-1100'])
def test_expected_status_decode_and_later_failure_are_opaque(site, mode, tmp_path, monkeypatch):
    serial = iter(range(40))
    monkeypatch.setattr(protocol.secrets, 'token_urlsafe', lambda size: MARKER + str(next(serial)))
    def response(status, body):
        if mode.startswith('nested-'):
            depth = int(mode.split('-')[1])
            return httpx.Response(status, text='[' * depth + '"' + MARKER + '"' + ']' * depth)
        if mode == 'malformed':
            return httpx.Response(status, text=MARKER)
        return httpx.Response(status, json=body)
    if site == 'protocol':
        monkeypatch.setattr(TestClient, 'post', lambda *a, **k: response(422, {'detail': MARKER}))
        report = failure_report(lambda: protocol.test_create_refuses_unknown_and_mixed(tmp_path))
    else:
        fixture = (authorization.api if site in ('authorization', 'scoped') else listing.directory).__wrapped__(tmp_path)
        value = next(fixture)
        client = value[0]
        try:
            if site == 'authorization':
                monkeypatch.setattr(client, 'post', lambda *a, **k: response(403, {'missing_grant': {'right': MARKER}}))
                call = lambda: authorization.test_named_owner_write_check_precedes_protocol(value)
            elif site == 'listing':
                monkeypatch.setattr(client, 'get', lambda *a, **k: response(200, {'queues': [{'name': 'a1', 'owner': MARKER, 'protocol': 'goals', 'my_rights': []}]}))
                call = lambda: listing.test_list_queues_owned_and_granted(value)
            else:
                monkeypatch.setattr(client, 'post', lambda *a, **k: response(201, {'token': MARKER, 'id': 'fake'}))
                def fail_later(*a, **k):
                    raise AssertionError('forced later failure')
                if site == 'issued':
                    monkeypatch.setattr(listing, 'listed', fail_later)
                    call = lambda: listing.test_list_queues_scoped_identity_and_revocation(value)
                else:
                    monkeypatch.setattr(client, 'get', fail_later)
                    call = lambda: authorization.test_scoped_metadata_authorization_and_response_share_snapshot(value, monkeypatch)
            report = failure_report(call)
        finally:
            fixture.close()
    assert 'Error' in report, 'forced failure not captured'
    assert MARKER not in report, 'synthetic bearer escaped in captured locals'
    if mode != 'later':
        assert 'AssertionError: response JSON decode failed' in report
    elif site in ('issued', 'scoped'):
        assert 'AssertionError: forced later failure' in report
    else:
        assert 'AssertionError: queue contract failed' in report
