"""Pure immutable request and plan construction after transactional resolution."""
from uuid import uuid4
from .authority import embedded_ref
from .contracts import SERIALIZATION, digest

# Technical material needs preserve M01 operations/roles/business requiredness.
MATERIALS = {'Image': ['IMAGE'], 'Images': ['IMAGE'], 'Datasheets': ['DOCUMENT'], 'Accessories': ['HTML', 'DOCUMENT'],
    'Variants': ['HTML', 'DOCUMENT'], 'Weight': ['HTML', 'DOCUMENT'], 'Length': ['HTML', 'DOCUMENT'],
    'Width': ['HTML', 'DOCUMENT'], 'Height': ['HTML', 'DOCUMENT'], 'Box Qty': ['HTML', 'DOCUMENT'],
    'Description': ['HTML', 'DOCUMENT'], 'Name': ['HTML', 'DOCUMENT'],
    'Google Product Category': ['HTML', 'DOCUMENT'], 'Manuf Link': ['HTML'],
    'Unit of Measure': ['HTML', 'DOCUMENT'], 'Brand': ['HTML', 'DOCUMENT'],
    'Model #': ['HTML', 'DOCUMENT'], 'Brand Name': ['HTML', 'DOCUMENT'],
    'Specification': ['HTML', 'DOCUMENT'], 'Attributes': ['HTML', 'DOCUMENT']}


def build_request(project_id, resolved, authority, created_at, *, predecessor=None, fixture_mode=False):
    task = resolved['task']; source = task['manifest']
    rows, work, mapping_gaps = [], [], []
    for ordinal, source_row in enumerate(source['rows']):
        goals = []
        for index, goal in enumerate(source_row['allowedOperationGoals']):
            classes = MATERIALS.get(goal['field'], ['UNMAPPED'])
            identity = digest({'rowId': source_row['rowId'], 'ordinal': index, 'goal': goal})
            goals.append({'goalId': identity, 'columnIndex': goal['columnIndex'], 'field': goal['field'],
                'inputRole': goal['role'], 'allowedOperation': goal['operation'],
                'materialClasses': classes,
                'reasonRef': embedded_ref('M01_GOAL', 'preparedTask.rows[' + str(ordinal) +
                    '].allowedOperationGoals[' + str(index) + ']', 1, goal)})
            for material in classes:
                work_id = digest({'rowId': source_row['rowId'], 'goalId': identity, 'materialClass': material})
                work.append({'workId': work_id, 'rowId': source_row['rowId'], 'goalId': identity,
                    'materialClass': material, 'operation': 'collection', 'columnIndex': goal['columnIndex'],
                    'reason': 'GOAL_MAPPING_UNAVAILABLE' if material == 'UNMAPPED' else 'EXECUTOR_DISABLED'})
            if classes == ['UNMAPPED']:
                mapping_gaps.append({'rowId': source_row['rowId'], 'goalId': identity, 'code': 'GOAL_MAPPING_UNAVAILABLE'})
        rows.append({'rowId': source_row['rowId'], 'ordinal': ordinal, 'snapshotId': source['snapshot']['id'],
            'sourceSpreadsheetId': source_row['source']['spreadsheetId'],
            'sourceSheetId': source_row['source']['sheetId'], 'sourceRow': source_row['sourceRow'],
            'partText': source_row['partText'], 'cellRefs': source_row['cellRefs'],
            'contextVersion': source_row['contextVersion'], 'protectedValues': source_row['protectedValues'],
            'goals': goals})
    bindings = {'appliedContext': source['appliedContext'],
        'applicationReceipt': source['appliedContext']['applicationReceipt'], 'selection': source['selection'],
        'columnPolicy': source['columnPolicy'], 'rules': source['rules'], 'snapshot': source['snapshot'],
        'markBinding': source.get('markBinding'), 'markReceipts': source.get('markReceipts', [])}
    request = {'format': 'M02_COLLECTION_REQUEST_V1', 'serialization': SERIALIZATION,
        'projectId': project_id, 'requestId': str(uuid4()), 'requestVersion': 1,
        'createdAt': created_at, 'reason': 'EXPLICIT_START', 'predecessorRef': predecessor,
        'preparedTaskRef': {'projectId': project_id, 'taskId': task['taskId'],
            'taskRevision': source['taskRevision'], 'workflowRevision': source['workflowRevision'],
            'manifestSha256': task['manifestSha256'], 'snapshotId': source['snapshot']['id'],
            'snapshotHash': source['snapshot']['hash'], 'producerGeneration': source['dependencyGeneration'],
            'restoreGeneration': source['restoreGeneration']},
        'inputBindings': bindings, 'rows': rows,
        'collectionPolicyRef': authority['refs']['COLLECTION'], 'resourcePolicyRef': authority['refs']['RESOURCE'],
        'freshnessPolicyRef': authority['refs']['FRESHNESS'], 'executorProfileRef': authority['refs']['EXECUTOR'],
        'grantRefs': authority['grantRefs'], 'configurationRevision': authority['configurationRevision'],
        'grantRevision': authority['grantRevision'], 'provenanceMode': source['provenanceMode'],
        'effectiveLimits': authority['bodies']['RESOURCE'], 'mappingGaps': mapping_gaps,
        'executionMode': 'SYNTHETIC_TEST_ONLY' if fixture_mode else 'DISABLED',
        'fixtureProfile': ({'format': 'M02_SYNTHETIC_TEST_PROFILE_V1', 'composition': 'fixed-synthetic-v1',
            'leaseSeconds': 30, 'heartbeatSeconds': 10, 'maxActionSeconds': 5, 'maxAttempts': 3,
            'networkRequests': 0, 'externalProcesses': 0, 'productionPackageEligible': False} if fixture_mode else None)}
    request['fingerprint'] = digest(request)
    plan = {'format': 'M02_PLAN_V1', 'planRevision': 1, 'requestFingerprint': request['fingerprint'],
        'rowIds': [row['rowId'] for row in rows], 'work': work, 'previousRef': None}
    plan['compatibilityDigest'] = digest(plan)
    return request, plan
