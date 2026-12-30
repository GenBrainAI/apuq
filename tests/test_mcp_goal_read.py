"""RS-0019: real stdio listings obey the same bound-goal visibility as HTTP."""
import asyncio
import json

import pytest

from conftest import acc
from test_mcp_stdio import local, client, body


@pytest.mark.parametrize('local', ['conversation'], indirect=True)
@pytest.mark.parametrize('goal_right,conversation_read,visible', [
    ('view', False, False),
    ('write', False, False),
    ('write', True, True),
])
def test_bound_goal_listing_requires_goal_and_conversation_read(local, goal_right, conversation_read, visible):
    q, _, _, _, _ = local
    q.revoke('owner', 'allowed', 'external', 'write')
    q.grant('owner', 'allowed', 'external', goal_right)
    q.create_conversation('owner', 'denied', id='private', objective='private objective',
                          instructions='private context', context={'doc': 'private document'})
    bound = q.add_goal('owner', 'allowed', 'secret-bound-goal', acceptance=acc(),
                       conversation='denied:private', instructions='secret-bound-instructions',
                       context_refs=['doc'])
    from protocol_fixtures import legacy_ordinary
    plain = legacy_ordinary(q, 'allowed', 'public ordinary goal', acceptance=acc())
    if conversation_read:
        q.grant('owner', 'denied', 'external', 'verify')
    before = (q.get(bound.ref), q.log(queue='allowed'))

    async def scenario():
        async with client(local) as c:
            for args in ({'queue': 'allowed'}, {'queue': 'allowed', 'state': 'todo'}):
                result = body(await c.call_tool('list', args))
                refs = {g['ref'] for g in result['goals']}
                assert plain.ref in refs  # a blanket empty list must fail
                assert (bound.ref in refs) is visible
                if not visible:
                    text = json.dumps(result)
                    for secret in ('secret-bound-goal', 'secret-bound-instructions', 'denied:private'):
                        credential_absent = secret not in text
                        assert credential_absent, 'credential found in output or store'
                else:
                    found = next(g for g in result['goals'] if g['ref'] == bound.ref)
                    assert found['instructions'] == 'secret-bound-instructions'
    asyncio.run(scenario())
    assert (q.get(bound.ref), q.log(queue='allowed')) == before
