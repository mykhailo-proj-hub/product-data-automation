"""Conditional writer orchestration, with unavailable production Google port.

Capability grants are constructor-injected by trusted server composition. A
provider's own flag, HTTP JSON and environment settings never grant capability.
"""
from __future__ import annotations

from typing import Protocol

from . import marks

REQUIRED_GUARANTEES = frozenset({'atomicSourceCAS', 'narrowTypedPatch', 'stableOperationLookup',
    'coherentReadback', 'authorizationValidation', 'externalRestoreFence'})


class ConditionalMarkPort(Protocol):
    def capability(self) -> dict | None: ...
    def conditional_write(self, plan: marks.MarkPlan, operation_key: str, execution_fence: dict) -> dict: ...
    def operation_status(self, operation_key: str) -> dict: ...
    def readback(self, target: marks.MarkPlan, operation_key: str) -> dict: ...


class UnavailableGooglePort:
    """No transport exists until an audited conditional Google adapter exists."""
    def capability(self):
        return None

    def conditional_write(self, *args):
        raise marks.MarkError('CAPABILITY_UNAVAILABLE', 'Safe Google Comment writes are unavailable.', 503)

    operation_status = conditional_write
    readback = conditional_write


class CapabilityRegistry:
    def __init__(self, grants=()):
        # Exact implementation type + observed configuration/test attestation.
        # Empty is the sole production configuration at present.
        self._grants = {implementation: marks.FrozenRecord.of(capability) for implementation, capability in grants}

    def resolve(self, provider):
        grant = self._grants.get(type(provider))
        if grant is None:
            return None
        value = grant.to_payload()
        if (not REQUIRED_GUARANTEES <= set(value.get('guarantees', [])) or
                not all(value.get(k) for k in ('providerId', 'capabilityId', 'implementationId',
                                               'configurationHash', 'testAttestationId')) or
                provider.capability() != value):
            return None
        return value


class MarkService:
    def __init__(self, store, *, provider=None, registry=None):
        self.store = store
        self.provider = provider or UnavailableGooglePort()
        self.registry = registry or CapabilityRegistry()

    def _capability(self):
        grant = self.registry.resolve(self.provider)
        return grant if grant and self.store.verifier_available() else None

    def capability(self):
        grant = self._capability()
        return {'state': 'AVAILABLE' if grant else 'UNAVAILABLE',
                'code': None if grant else 'CAPABILITY_UNAVAILABLE',
                'providerId': grant['providerId'] if grant else 'google-sheets'}

    def plan_marks(self, project_id, body):
        return self.store.plan_marks(project_id, body)

    @staticmethod
    def _fence(op):
        return {'restoreGeneration': op['restoreGeneration'], 'leaseToken': op['leaseToken'],
                'operationId': op['operationId'], 'providerId': op['providerId']}

    @staticmethod
    def _terminal(outcome, op, capability, fence):
        if not isinstance(outcome, dict) or outcome.get('state') not in {'REJECTED', 'NO_WRITE'}:
            return False
        return all(outcome.get(k) == v for k, v in {
            'operationKey': op['operationId'], 'planHash': op['plan']['planHash'],
            'executionFence': fence, 'providerId': capability['providerId'],
            'capabilityId': capability['capabilityId'], 'terminal': True,
            'predicateHash': marks.digest(op['plan']['conditionalPredicate'])}.items())

    def _observe(self, project_id, op, *, write):
        cap = self._capability()
        if not cap:
            return None
        fence = op.get('executionFence') or self._fence(op)
        try:
            plan = marks.MarkPlan.of(op['plan'], descriptors=[marks.MarkDescriptor.of(d) for d in op.get('descriptors', [])])
            outcome = (self.provider.conditional_write(plan, op['operationId'], fence) if write
                       else self.provider.operation_status(op['operationId']))
            if self._terminal(outcome, op, cap, fence):
                return self.store.finalize(project_id, op['operationId'], lease_token=op['leaseToken'],
                    terminal_no_write=outcome, code=outcome.get('code', 'PROVIDER_REJECTED'))
            observation = self.provider.readback(plan, op['operationId'])
            evidence = marks.validate_write_and_readback(plan, outcome, observation, cap,
                operation_key=op['operationId'], execution_fence=fence)
            return self.store.finalize(project_id, op['operationId'], lease_token=op['leaseToken'], evidence=evidence)
        except Exception as error:
            # Any ambiguous transport/provider/readback failure is durable
            # UNKNOWN. No retry, new attempt, zero-write claim or silent success.
            return self.store.finalize(project_id, op['operationId'], lease_token=op['leaseToken'],
                code=error.code if isinstance(error, marks.MarkError) else 'PROVIDER_OUTCOME_UNCERTAIN')

    def execute_marks(self, project_id, body):
        capability = self._capability()
        transfers = {}
        if capability:
            for candidate in self.store.transfer_candidates(project_id, body.get('planIds')):
                if marks.digest(candidate['capability']) != marks.digest(capability):
                    continue
                try:
                    # A revoked receipt is historical evidence, not permission
                    # to drop a resource fence. Independently look up its stable
                    # remote operation identity before an atomic claim transfer.
                    status = self.provider.operation_status(candidate['previousOperationId'])
                    if status.get('state') == 'COMMITTED' and marks.digest(status) == marks.digest(candidate['commit']):
                        transfers[candidate['previousOperationId']] = {'candidate': candidate, 'status': status}
                except Exception:
                    pass  # Uncertain terminal status retains the old claim.
        result = self.store.claim(project_id, body, capability, terminal_transfers=transfers)
        for claim in result.pop('claimed', []):
            op = self.store.observation_request(project_id, claim['operationId'])
            if op['state'] == 'SENT' and op['leaseToken'] == claim['leaseToken']:
                self._observe(project_id, op, write=True)
        result['workflow'] = self.store.workflow.read_workflow(project_id)
        return result

    def reconcile_marks(self, project_id, body):
        result = self.store.reconcile_command(project_id, body)
        result.pop('claimed', None)
        # Replaying reconciliation is safe: every provider call is read-only.
        if self._capability():
            for oid in result['receipt']['operationIds']:
                op = self.store.observation_request(project_id, oid)
                if op['state'] in {'SENT', 'UNKNOWN'}:
                    self._observe(project_id, op, write=False)
        result['workflow'] = self.store.workflow.read_workflow(project_id)
        return result

    def read_mark_operation(self, project_id, operation_id):
        return self.store.read_operation(project_id, operation_id)

    def repair_unknown(self, project_id, operation_id, recovery_evidence_ref, expected, *, recovery_authority=None):
        # Recovery is an internal audited authority, never a public force-success
        # switch. It resolves independent terminal/fencing evidence via lookup.
        if recovery_authority is None:
            raise marks.MarkError('RECOVERY_AUTHORITY_REQUIRED', 'Audited terminal/fencing recovery authority is required.', 403)
        recovery_authority.check(project_id, operation_id, recovery_evidence_ref, expected)
        op = self.store.observation_request(project_id, operation_id)
        if op['state'] != 'UNKNOWN':
            raise marks.MarkError('MARK_NOT_UNKNOWN', 'Only an uncertain operation can be repaired.', 409)
        return self._observe(project_id, op, write=False)


def create_mark_service(workflow_store):
    """Production factory intentionally has no provider/environment selector."""
    from .mark_store import PostgresMarkStore
    return MarkService(PostgresMarkStore(workflow_store))
