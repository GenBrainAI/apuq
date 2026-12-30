"""Fixed refusal metadata, never exception strings, bodies or bearer values."""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
import inspect
from .names import IDENTITY_RULE, QUEUE_RULE, identity_problem, queue_problem, shown  # noqa: F401 (core imports them here)

from .errors import APUQError, ResultTooLarge

_ACTIVE = ContextVar('apuq_refusal_operation', default=False)
REASONS = {
    'MissingGrant': 'missing_grant', 'RoleRefused': 'wrong_role',
    'StateRefused': 'wrong_state', 'Conflict': 'version_conflict',
    'WipFull': 'wip_limit', 'ResultTooLarge': 'result_too_large', 'StaleClaim': 'stale_claim',
    'RevisionConflict': 'revision_conflict',
}


def safe_identity(actor):
    if actor is None:
        return "[unauthenticated]"
    # A valid bearer is 48+ URL-safe characters. Never persist token-shaped input,
    # even if a direct library caller mistakenly supplies it as the actor name.
    # names.py holds the rule; issue, hash-token, grant and queue create apply the same one,
    # so every name that can be made is recorded here by name (ceo 19768).
    if identity_problem(actor):
        return '[redacted]'
    return actor


def record_refusals(op, target, reference=False):
    """Audit once at the outermost core operation, preserving the original refusal."""
    def decorate(function):
        signature = inspect.signature(function)

        @wraps(function)
        def wrapped(self, *args, **kwargs):
            if _ACTIVE.get():
                return function(self, *args, **kwargs)
            bound = signature.bind(self, *args, **kwargs).arguments
            marker = _ACTIVE.set(True)
            try:
                return function(self, *args, **kwargs)
            except APUQError as error:
                # ResultTooLarge by type only: other 422s stay unrecorded (result-field.md §5).
                if error.status in {403, 409} or isinstance(error, ResultTooLarge):
                    queue = bound[target]
                    if reference:
                        queue = queue.rpartition(':')[0]
                    self.record_refusal(bound['actor'], queue, op, error.status,
                                        REASONS.get(type(error).__name__, 'operation_refused'))
                raise
            finally:
                _ACTIVE.reset(marker)
        return wrapped
    return decorate
