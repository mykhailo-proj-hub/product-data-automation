"""Typed lineage for closure of a retained broker run that never started."""
from .document_stop import exact_never_started_identity

ACK = 'ACK_NEVER_STARTED'
CLEANUP = 'neverStartedCleanup'
NO_START = 'M02_BROKER_NEVER_STARTED_V1'
CLEANUP_PROOF = 'M02_BROKER_NEVER_STARTED_CLEANUP_V1'
UNKNOWN = 'DOCUMENT_TERMINAL_OUTPUT_UNKNOWN'
_OUTPUT_KEYS = frozenset({'outputSha256', 'outputSizeBytes', 'outputFailure', 'diagnosticSha256', 'diagnosticSizeBytes'})


def is_close(verb, body):
    return verb == ACK or (verb == 'STOP' and CLEANUP in body)


def references(verb, body):
    basis = body[CLEANUP] if verb == 'STOP' else body
    refs = [basis['stopReceiptSha256']]
    if verb == ACK:
        refs.append(basis['cleanupReceiptSha256'])
        if basis['previousHoldReceiptSha256'] is not None:
            refs.append(basis['previousHoldReceiptSha256'])
    return refs


def evidence_matches(verb, body, lookup):
    """Check each referenced authenticated request and receipt in order."""
    basis = body[CLEANUP] if verb == 'STOP' else body
    stop = lookup(basis['stopReceiptSha256'])
    if not stop:
        return False
    request, receipt = stop
    terminal = receipt['body'].get('terminalProof') or {}
    if (request['verb'] != 'STOP' or CLEANUP in request['body'] or receipt['state'] != 'TERMINAL'
            or not exact_never_started_identity(terminal, request)
            or _OUTPUT_KEYS.intersection(receipt['body'])):
        return False
    if verb != ACK:
        return True
    cleanup = lookup(basis['cleanupReceiptSha256'])
    if not cleanup:
        return False
    request, receipt = cleanup
    cleanup_body = request['body'].get(CLEANUP, {})
    observation = receipt['body'].get(CLEANUP, {})
    if (request['verb'] != 'STOP' or receipt['state'] != 'TERMINAL'
            or receipt['body'].get('containerAbsent') is not True
            or observation.get('format') != CLEANUP_PROOF
            or observation.get('containerAbsent') is not True
            or observation.get('containerId') != terminal.get('containerId')
            or receipt['body'].get('terminalProof') != terminal
            or _OUTPUT_KEYS.intersection(receipt['body'])
            or any(source.get(key) != basis[key] for source in (cleanup_body, observation)
                   for key in ('stopReceiptSha256', 'sqlReceiptSha256'))):
        return False
    previous = basis['previousHoldReceiptSha256']
    if previous is None:
        return True
    hold = lookup(previous)
    if not hold:
        return False
    request, receipt = hold
    return (request['verb'] == ACK and receipt['state'] == 'COMMAND_REJECTED'
            and receipt['body'].get('neverStartedAckHold') is True
            and isinstance(receipt['body'].get('holdReason'), str)
            and request['body']['previousHoldReceiptSha256'] is None
            and all(request['body'][key] == basis[key] for key in (
                'stopReceiptSha256', 'sqlReceiptSha256', 'cleanupReceiptSha256')))
