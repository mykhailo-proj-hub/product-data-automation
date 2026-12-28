"""Pure source and editorial-policy binding preimages."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any

def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def binding(report):
    result = {'runId': report['runId'], 'reviewRevision': report['reviewRevision'],
              'decisionDigest': digest(report.get('currentDecisions', {}))}
    if report.get('sourceConflicts'):
        result['sourceConflictSha256'] = digest(report['sourceConflicts'])
    if 'textBrandRules' in report:
        result['textBrandRulesSha256'] = digest(policy_binding(report))
    if report.get('photoSelection', {}).get('sha256'):
        result['photoSelectionSha256'] = report['photoSelection']['sha256']
    if report.get('rowResolutionDigest'):
        result['rowResolutionDigest'] = report['rowResolutionDigest']
    return result


class _BindingScope:
    """Successful consumer binding only, for one immutable report/build.

    Calculation stays at the consumer's original callsite. Wrong report identity
    falls back to a fresh calculation; every return owns an independent copy.
    Guard validation deliberately does not use this scope.
    """

    def __init__(self, report):
        self._report = report
        self._binding = None

    def get(self, report, calculate):
        if report is not self._report:
            return deepcopy(calculate(report))
        if self._binding is None:
            self._binding = deepcopy(calculate(report))
        return deepcopy(self._binding)


def policy_binding(report):
    from product_mvp.fields.text.preparation import policy_sha256
    snapshot = report.get('textBrandRules')
    result = {'policySha256': policy_sha256(report.get('projectId', ''), snapshot)}
    if snapshot is not None:
        result.update(revision=snapshot['revision'], contextSha256=snapshot.get('contextSha256'),
                      provenance=snapshot['provenance'], contextCurrent=snapshot.get('contextCurrent', False))
    return result
