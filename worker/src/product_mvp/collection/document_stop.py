"""Pure document lifecycle closure; authenticated receipt import is separate.

Callers must reopen the private wire chain through DocumentBrokerStore before
using these functions. A signed receipt alone is not proof of physical stop.
"""
from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import re
from pathlib import PureWindowsPath

from . import document_broker_protocol as w


def _require(condition, message):
    if not condition:
        raise w.ProtocolError(message)


def _date(value):
    _require(isinstance(value, str) and not value.startswith('0001-'), 'Actual lifecycle timestamp required.')
    matched = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(?:Z|\+00:00)', value)
    _require(matched is not None, 'Exact UTC lifecycle timestamp required.')
    try:
        result = datetime.fromisoformat(matched[1] + '+00:00')
    except ValueError:
        raise w.ProtocolError('Invalid lifecycle timestamp.') from None
    _require(result.tzinfo is not None, 'UTC lifecycle timestamp required.')
    return result, int((matched[2] or '').ljust(9, '0'))


def validate_installation(value, *, test_installation_id=None):
    """Check an admitted immutable descriptor, never a child-selected policy."""
    _require(isinstance(value, dict) and value.get('format') == 'M02_DOCUMENT_BROKER_INSTALLATION_V1',
             'Admitted installed broker descriptor required.')
    for key in ('installationId', 'brokerId', 'parentId'):
        w.identity(value.get(key))
    for key in ('policySha256', 'hostManifestSha256', 'codeSha256', 'sandboxPolicySha256'):
        w.sha256(value.get(key))
    for key in ('storageRootId', 'daemonId', 'receiptKeyId', 'journalGeneration', 'linuxBootId'):
        _require(isinstance(value.get(key), str) and 0 < len(value[key]) <= 512, 'Installed identity missing.')
    policy = value.get('policy')
    if test_installation_id is not None:
        w.identity(test_installation_id)
        _require(test_installation_id == value['installationId'], 'Trusted test installation UUID differs.')
    _require(isinstance(policy, dict) and policy.get('format') == 'M02_BROKER_POLICY_V1'
             and type(policy.get('fixtureInstallation')) is bool
             and (policy['fixtureInstallation'] is False or test_installation_id == value['installationId']),
             'Fixture or unbound broker policy is unavailable.')
    _require(w.digest(policy) == value['policySha256'], 'Installed policy digest differs.')
    for key in ('installationId', 'brokerId', 'parentId', 'storageRootId', 'daemonId', 'imageId', 'codeSha256', 'maxOutputBytes'):
        _require(policy.get(key) == value.get(key), 'Installed policy identity differs.')
    _require(isinstance(value.get('imageId'), str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value['imageId']),
             'Exact installed image required.')
    _require(value['sandboxPolicySha256'] == w.digest(w.SANDBOX_POLICY), 'Installed sandbox policy differs.')
    w.integer(value.get('maxOutputBytes'), 1, w.MAX_OUTPUT_BYTES)
    manifest = value.get('hostInstallManifest')
    _require(isinstance(manifest, dict) and manifest.get('format') == 'M02_BROKER_HOST_INSTALL_V1',
             'Host installation manifest required.')
    raw = w.canonical_bytes(manifest)
    if 'hostManifestBytesBase64' in value:
        try:
            raw = base64.b64decode(value['hostManifestBytesBase64'], validate=True)
        except (ValueError, TypeError):
            raise w.ProtocolError('Invalid retained host manifest bytes.') from None
        _require(w.decode_json(raw) == manifest, 'Host manifest bytes differ from admitted body.')
    _require(hashlib.sha256(raw).hexdigest() == value['hostManifestSha256'], 'Host manifest digest differs.')
    for key in ('runtimeExecutable', 'runtimeSha256'):
        _require(manifest.get(key) == policy.get(key) and manifest.get(key) is not None,
                 'Installed host runtime differs.')
    policy_raw = w.canonical_bytes(policy)
    if 'policyBytesBase64' in value:
        try:
            policy_raw = base64.b64decode(value['policyBytesBase64'], validate=True)
        except (ValueError, TypeError):
            raise w.ProtocolError('Invalid retained policy bytes.') from None
        _require(w.decode_json(policy_raw) == policy, 'Raw host policy differs from admitted policy body.')
    _require(w.sha256(manifest.get('policySha256')) == hashlib.sha256(policy_raw).hexdigest(),
             'Host manifest raw policy binding differs.')
    entries = manifest.get('files')
    _require(isinstance(entries, list) and 5 <= len(entries) <= 4100, 'Bounded installed code manifest required.')
    paths = set()
    for entry in entries:
        w.exact(entry, {'path', 'sha256'})
        path = entry['path']
        _require(isinstance(path, str) and path and path not in paths and not path.startswith(('/', '\\'))
                 and '..' not in path.replace('\\', '/').split('/'), 'Unsafe installed code manifest path.')
        w.sha256(entry['sha256'])
        paths.add(path)
    mailbox = w.exact(value.get('mailbox'), {'inbox', 'outbox', 'mappingId'})
    _require(all(isinstance(v, str) and v for v in mailbox.values()), 'Explicit parent mailbox mapping required.')
    return value


def _metadata(installation, prepare, run, *, test_installation_id=None):
    validate_installation(installation, test_installation_id=test_installation_id)
    _require(run.get('installationRef') == {'installationId': installation['installationId'], 'sha256': w.digest(installation)},
             'Original run installed descriptor differs.')
    _require(prepare.get('verb') == 'PREPARE', 'Original PREPARE required.')
    w.validate_body('PREPARE', prepare['body'])
    _require(all(prepare.get(key) == installation[key] for key in ('installationId', 'parentId')),
             'PREPARE installation differs.')
    template = prepare['body']['childContextTemplate']
    _require(prepare['runId'] == run['runId'] and prepare['dispatchSha256'] == template['dispatchRef']['sha256']
             and template['dispatchRef']['dispatchId'] == run['dispatchId'], 'Original run/dispatch differs.')
    deadline = template['deadline']
    _require(deadline == {'attemptDeadlineAt': run['deadlineAt'],
        'attemptDeadlineMonotonicMilliseconds': run['deadlineMonotonicMilliseconds'], 'hostBootId': run['hostBootId']}
        and deadline['hostBootId'] == installation['linuxBootId'], 'Original Linux deadline domain differs.')
    _require(run['permitSha256'] == prepare['body']['permitSha256'], 'Original permit differs.')
    composition = template['compositionManifest']
    _require(composition.get('imageSha256') == installation['imageId'][7:]
        and composition.get('sandboxPolicySha256') == installation['sandboxPolicySha256']
        and composition.get('installedComposition', {}).get('codeSha256') == installation['codeSha256'],
        'Admitted child composition differs from installed policy.')
    job = template['job']
    return w.make_launch_metadata(run['runId'], prepare['dispatchSha256'], template,
        prepare['body']['permitSha256'], max_output_bytes=min(installation['maxOutputBytes'], job['limits']['max_output_bytes']),
        input_artifacts={'DOCUMENT': {'sha256': prepare['body']['inputSha256'], 'sizeBytes': prepare['body']['inputSizeBytes']},
                        'INVENTORY': prepare['body']['inventoryInput']})


def _receipt(installation, prepare, receipt, metadata):
    _require(isinstance(receipt, dict) and all(receipt.get(key) == prepare[key]
        for key in ('installationId', 'runId', 'dispatchSha256'))
        and receipt.get('brokerId') == installation['brokerId'], 'Receipt installation/run differs.')
    w.sha256(receipt.get('sha256'))
    _require(receipt.get('body', {}).get('metadataSha256') == w.digest(metadata), 'Sealed launch metadata differs.')


def config_sha256(installation, prepare, nonce):
    """Reproduce the fixed Windows broker create config without host IO.

    This is versioned by the admitted host-code manifest. Parent-local mailbox
    paths never substitute for Windows broker-private container mount sources.
    """
    w.identity(nonce)
    template = prepare['body']['childContextTemplate']
    root = PureWindowsPath(installation['hostInstallManifest']['installationRoot'])
    _require(root.is_absolute(), 'Absolute admitted Windows installation root required.')
    code = installation['policy'].get('codeDirectory')
    _require(isinstance(code, str) and PureWindowsPath(code).is_absolute(), 'Absolute installed child code required.')
    child_code = ('import runpy,sys;sys.path.insert(0,"/opt/m02-code");'
                  'runpy.run_module("product_mvp.collection.document_worker",run_name="__main__")')
    fixed = {'network': 'none', 'user': '1001:1001', 'readOnlyRoot': True, 'capDrop': ['ALL'],
        'securityOpt': ['no-new-privileges'], 'ipc': 'none', 'cgroupNamespace': 'private', 'restart': 'no',
        'autoRemove': False, 'nanoCpus': 1000000000, 'logDriver': 'json-file',
        'logOptions': {'max-size': '32m', 'max-file': '2'}, 'entrypoint': ['python'],
        'command': ['-I', '-B', '-c', child_code]}
    private = root / 'private' / prepare['runId']
    return w.digest({'name': 'm02doc-' + installation['installationId'][:8] + '-' + prepare['runId'],
        'labels': {'m02.installation': installation['installationId'], 'm02.run': prepare['runId'],
            'm02.dispatch': prepare['dispatchSha256'], 'm02.nonce': nonce, 'm02.code': installation['codeSha256']},
        'imageId': installation['imageId'], 'memoryBytes': template['memoryBytes'],
        'processLimit': template['processLimit'], 'fixedPolicy': fixed, 'temporaryBytes': template['temporaryBytes'],
        'codeDirectory': code, 'inputFile': str(private / 'document.pdf'), 'metadataFile': str(private / 'launch.json'),
        'inventoryFile': str(private / 'inventory.json') if prepare['body']['inventoryInput'] is not None else None})


def child_bound(installation, prepare_request, created_receipt, run, *, test_installation_id=None):
    metadata = _metadata(installation, prepare_request, run, test_installation_id=test_installation_id)
    _receipt(installation, prepare_request, created_receipt, metadata)
    _require(created_receipt.get('state') == 'CREATED', 'Exact CREATED receipt required.')
    body = created_receipt['body']
    _require(isinstance(body.get('containerId'), str) and re.fullmatch('[0-9a-f]{64}', body['containerId']),
             'Exact container identity required.')
    w.identity(body.get('nonce'))
    w.sha256(body.get('configSha256'))
    _require(body['configSha256'] == config_sha256(installation, prepare_request, body['nonce']),
             'CREATED create config differs from admitted fixed Windows configuration.')
    _date(body.get('createdAt'))
    for key in ('installationId', 'storageRootId', 'daemonId', 'imageId'):
        _require(body.get(key) == installation[key], 'CREATED installed identity differs.')
    _require(body.get('bootstrapManifestSha256') == installation['policySha256'], 'CREATED policy differs.')
    return {'format': 'M02_DOCUMENT_CHILD_BOUND_V1', 'runId': run['runId'],
        'dispatchRef': prepare_request['body']['childContextTemplate']['dispatchRef'],
        'installationRef': {'installationId': installation['installationId'], 'sha256': w.digest(installation)},
        'createdReceiptRef': {'sha256': created_receipt['sha256']}, 'metadataSha256': w.digest(metadata),
        'containerId': body['containerId'], 'createdAt': body['createdAt'], 'creationNonce': body['nonce'],
        'configSha256': body['configSha256'], 'daemonId': body['daemonId'], 'imageId': body['imageId']}


_NEVER_CREATED_KEYS = {'format', 'runId', 'dispatchSha256', 'createIntent', 'releaseAuthorized', 'containerId'}
_NEVER_RELEASED_KEYS = _NEVER_CREATED_KEYS | {'creationNonce', 'configSha256', 'daemonId', 'createdAt'}


def exact_never_started_identity(proof, request):
    if (not isinstance(proof, dict) or proof.get('format') != 'M02_BROKER_NEVER_STARTED_V1'
            or proof.get('runId') != request['runId'] or proof.get('dispatchSha256') != request['dispatchSha256']
            or proof.get('releaseAuthorized') is not False):
        return False
    if proof.get('createIntent') is False:
        return set(proof) == _NEVER_CREATED_KEYS and proof.get('containerId') is None
    if proof.get('createIntent') is not True or set(proof) != _NEVER_RELEASED_KEYS:
        return False
    try:
        w.sha256(proof['containerId'])
        w.sha256(proof['configSha256'])
        w.identity(proof['creationNonce'])
        _date(proof['createdAt'])
    except (w.ProtocolError, TypeError, ValueError):
        return False
    return isinstance(proof['daemonId'], str) and bool(proof['daemonId'])


def verify_stop(installation, prepare_request, terminal_receipt, run, bound, *, commands, created_receipt=None,
                test_installation_id=None):
    """Return reopenable closure or reject; absence and arbitrary flags never stop."""
    metadata = _metadata(installation, prepare_request, run, test_installation_id=test_installation_id)
    _receipt(installation, prepare_request, terminal_receipt, metadata)
    _require(terminal_receipt.get('state') in ('TERMINAL', 'ACK_RETAINED'), 'Authenticated terminal state required.')
    body = terminal_receipt['body']
    proof = body.get('terminalProof')
    _require(isinstance(proof, dict) and proof.get('runId') == run['runId']
        and proof.get('dispatchSha256') == prepare_request['dispatchSha256'], 'Exact terminal proof required.')
    for command in commands:
        _require(command.get('runId') == run['runId'] and command.get('dispatchSha256') == prepare_request['dispatchSha256'],
                 'Stop command history differs from original run.')
    evidence = bound.get('evidence', bound) if bound is not None else None
    created_sha = None
    if created_receipt is not None:
        expected = child_bound(installation, prepare_request, created_receipt, run, test_installation_id=test_installation_id)
        _require(evidence == expected, 'Committed CHILD_BOUND differs from exact CREATED identity.')
        created_sha = created_receipt['sha256']
    kind = proof.get('format')
    if kind == 'M02_DOCKER_TERMINAL_V1':
        w.exact(proof, {'format', 'containerId', 'daemonId', 'installationId', 'creationNonce', 'createdAt',
            'runId', 'dispatchSha256', 'configSha256', 'imageId', 'startedAt', 'finishedAt', 'exitCode',
            'oomKilled', 'running', 'restarting', 'pid', 'waitExitCode', 'stopObservations'})
        _require(created_receipt is not None, 'Container terminal requires retained CREATED/CHILD_BOUND.')
        for key in ('containerId', 'creationNonce', 'createdAt', 'configSha256', 'daemonId', 'imageId'):
            _require(proof.get(key) == evidence[key], 'Terminal container identity differs.')
        _require(proof.get('installationId') == installation['installationId'], 'Terminal installation differs.')
        _require(proof.get('running') is False and proof.get('restarting') is False
            and type(proof.get('pid')) is int and proof['pid'] == 0, 'Container is not exactly stopped.')
        w.integer(proof.get('exitCode'), -2147483648, 2147483647)
        w.integer(proof.get('waitExitCode'), -2147483648, 2147483647)
        _require(proof['exitCode'] == proof['waitExitCode'] and type(proof.get('oomKilled')) is bool,
                 'Final inspect/wait exit proof differs.')
        observations = proof['stopObservations']
        _require(isinstance(observations, list) and len(observations) <= 2, 'Bounded stop observations required.')
        for observation in observations:
            w.exact(observation, {'command', 'succeeded'})
            _require(observation['command'] in ('stop', 'kill') and type(observation['succeeded']) is bool,
                     'Typed stop observation required.')
        _require(_date(proof['createdAt']) <= _date(proof.get('startedAt')) <= _date(proof.get('finishedAt')),
                 'Terminal lifecycle dates disagree.')
    elif kind == 'M02_BROKER_NEVER_STARTED_V1':
        _require(proof.get('releaseAuthorized') is False and not any(command.get('verb') == 'RELEASE' for command in commands),
                 'Never-start proof conflicts with retained RELEASE.')
        if proof.get('createIntent') is False:
            w.exact(proof, _NEVER_CREATED_KEYS)
            _require(proof.get('containerId') is None and created_receipt is None and evidence is not None
                and evidence.get('format') == 'M02_DOCUMENT_NO_CHILD_BOUND_V1'
                and evidence.get('runId') == run['runId']
                and evidence.get('installationRef') == {'installationId': installation['installationId'], 'sha256': w.digest(installation)}
                and evidence.get('prepareRequestSha256') == w.digest(prepare_request)
                and evidence.get('brokerReceiptSha256') == terminal_receipt['sha256'], 'Exact never-created binding required.')
        else:
            w.exact(proof, _NEVER_RELEASED_KEYS)
            _require(proof.get('createIntent') is True and created_receipt is not None,
                     'Never-released container requires actual CREATED binding.')
            for key in ('containerId', 'creationNonce', 'createdAt', 'configSha256', 'daemonId'):
                _require(proof.get(key) == evidence[key], 'Never-released container identity differs.')
    else:
        raise w.ProtocolError('Unproven lifecycle cannot release occupancy.')
    return {'format': 'M02_DOCUMENT_STOP_CLOSURE_V1', 'installationId': installation['installationId'],
        'installationRef': {'installationId': installation['installationId'], 'sha256': w.digest(installation)},
        'brokerReceiptSha256': terminal_receipt['sha256'], 'prepareRequestSha256': w.digest(prepare_request),
        'runId': run['runId'], 'dispatchSha256': prepare_request['dispatchSha256'],
        'metadataSha256': w.digest(metadata), 'createdReceiptSha256': created_sha, 'proof': proof}
