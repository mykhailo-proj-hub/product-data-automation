"""Local worker principals; browser input never selects an agent principal."""
from dataclasses import dataclass
from typing import Literal

from product_mvp.operator.store import OperatorStoreError


@dataclass(frozen=True)
class ReviewActor:
    kind: Literal['HUMAN', 'AI_AGENT']
    actor_id: str

    def __post_init__(self):
        if (self.kind not in {'HUMAN', 'AI_AGENT'} or not isinstance(self.actor_id, str)
                or self.actor_id != self.actor_id.strip() or not 1 <= len(self.actor_id) <= 120):
            raise OperatorStoreError('A typed review actor with a stable nonblank ID is required')


OWNER = ReviewActor('HUMAN', 'owner')


def require_owner_approval(target, action, reviewer, explicit_actor):
    if action != 'APPROVE' or not (target.get('ownerSpecification') or target.get('ownerDescription')):
        return
    error = 'OWNER_DESCRIPTION' if target.get('ownerDescription') else 'OWNER_SPEC'
    if explicit_actor != OWNER:
        raise OperatorStoreError(error + '_EXPLICIT_AUTHORIZATION_REQUIRED')
    if reviewer.strip() == OWNER.actor_id:
        raise OperatorStoreError(error + '_RELAY_REVIEWER_REQUIRED')


def bind_actor(request, actor=None):
    """Bind a typed local principal before persistence and idempotency lookup.

    Existing human callers need no new argument. Flat actor fields in request
    dictionaries are never authority; the future local CLI passes ReviewActor.
    """
    if any(key in request for key in ('actor_kind', 'actor_id', 'actorKind', 'actorId')):
        raise OperatorStoreError('Actor fields require the typed local worker principal')
    reviewer = request.get('reviewer', '')
    if actor is None:
        if not isinstance(reviewer, str) or reviewer.strip().upper() == 'AI_AGENT':
            raise OperatorStoreError('AI_AGENT requires an explicit local worker principal')
        actor = ReviewActor('HUMAN', reviewer.strip())
    if not isinstance(actor, ReviewActor):
        raise OperatorStoreError('A typed local worker principal is required')
    return {**request, 'actor_kind': actor.kind, 'actor_id': actor.actor_id}


def journal_request(request):
    '''Keep the historical HUMAN journal bytes when the reviewer is its principal.'''
    if request['actor_kind'] == 'HUMAN' and request['actor_id'] == request['reviewer'].strip():
        return {key: value for key, value in request.items() if key not in ('actor_kind', 'actor_id')}
    return request


def canonical_principal(request):
    """Missing actor metadata means the historical HUMAN reviewer, never AI."""
    if 'actor_kind' not in request and 'actor_id' not in request:
        return {**request, 'actor_kind': 'HUMAN', 'actor_id': request['reviewer'].strip()}
    return request


def same_request(stored, current):
    return canonical_principal(stored) == canonical_principal(current)
