"""G085 D4, team-apuq's stage-2 NIT-1: the route contract asserts the exact set each M5 script calls.

`called_routes` (in the frozen test) only proves the parsed set is non-empty; a call its regex missed would drop out
of the contract silently. Pinning the exact set per script makes any added, removed or unparsed call fail here.
"""
import pytest

from test_fix_g085_d4_m5_check_routes import called_routes, served

EXPECTED = {
    'm5-image-check.py': {('GET', '/whoami'), ('POST', '/queues'), ('GET', '/queues/m5-missing'),
                          ('GET', '/queues/m5-persistence')},
    'kind-aws-check.py': {('GET', '/whoami'), ('GET', '/queues/known-missing')},
}


@pytest.mark.parametrize('script', sorted(EXPECTED))
def test_each_m5_script_calls_exactly_its_served_routes(script):
    assert called_routes(script) == EXPECTED[script]
    assert all(served(*route) for route in EXPECTED[script])
