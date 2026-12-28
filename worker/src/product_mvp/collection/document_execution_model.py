"""Parent document execution values; no scheduler or process authority."""
from dataclasses import dataclass
from copy import deepcopy
from . import contracts as c
from .document_model import canonical_digest


@dataclass(frozen=True)
class VerifiedDocumentInput:
    snapshot_sha256: str
    receipt: dict
    material: dict


@dataclass(frozen=True)
class VerifiedDocumentCompletion:
    completion: dict
    blob_ref: dict
    canonical_body: str
    snapshot_sha256: str


def document_work(source,input_id,operation,composition_ref,*,physical_page=None,route=None,
                  inventory_checkpoint_id=None,page_plan_id=None,dependencies=()):
    identity={'inputId':input_id,'operation':operation,'physicalPage':physical_page,'route':route,
              'compositionRef':composition_ref,'dependencyDigest':c.digest(list(dependencies))}
    work={key:deepcopy(value) for key,value in source.items() if key not in
          {'workId','workDefinitionSha256','stage','parents','dependencyRefs','reason'}}
    work.update(workId=c.digest(identity),stage=operation,materialClass='PDF',operation='collection',
        sourceWorkId=source['workId'],inputId=input_id,physicalPage=physical_page,route=route,
        inventoryCheckpointId=inventory_checkpoint_id,pagePlanId=page_plan_id,
        compositionRef=composition_ref,parents=[source['workId']],dependencyRefs=deepcopy(list(dependencies)),
        reason='DOCUMENT_INPUT_VERIFIED')
    return work


def accounting(intent,run,completion,clock,*,terminal_receipt_sha256):
    """Conservative parent occupied interval in the original Linux clock domain."""
    first=run.get('dispatchClock')
    if (not isinstance(first,dict) or first.get('bootId')!=intent['hostBootId']
            or clock.get('bootId')!=intent['hostBootId']
            or not c.strict_integer(first.get('monotonicMilliseconds'))
            or not c.strict_integer(clock.get('monotonicMilliseconds'),first['monotonicMilliseconds'])):
        return None
    resource=completion['resourceReceipt']
    child=resource['elapsedMilliseconds']
    interval=clock['monotonicMilliseconds']-first['monotonicMilliseconds']
    actual={key:resource[key] for key in ('digitalPageAttempts','heavyPageAttempts','ocrPageAttempts',
                                         'peakMemoryBytes','temporaryBytes')}
    actual['activeMilliseconds']=max(child,interval)
    return {'format':'M02_DOCUMENT_ACCOUNTING_V1','projectId':intent['projectId'],'dispatchId':intent['dispatchId'],
        'runId':run['runId'],'clockContinuity':'SAME_BOOT_MONOTONIC','policy':'CONSERVATIVE_OCCUPIED_INTERVAL_V1',
        'firstClock':first,'terminalObservedClock':deepcopy(clock),'childElapsedMilliseconds':child,
        'occupiedIntervalMilliseconds':interval,'actual':actual,'terminalReceiptSha256':terminal_receipt_sha256}


def record(identity,body,**columns):
    return {'identity':str(identity),'body':body,'sha256':canonical_digest(body),**columns}


def validate_resource_partition(value):
    keys={'format','processMemoryBytes','httpMemoryBytes','documentMemoryBytes','parentMemoryBytes','httpBaseMemoryBytes','httpChildMemoryBytes'}
    if (not isinstance(value,dict) or set(value)!=keys or value.get('format')!='M02_INSTALLED_RESOURCE_PARTITION_V1'
            or any(not c.strict_integer(value.get(key),1,8*1024**3) for key in keys-{'format'})
            or value['httpMemoryBytes']+value['documentMemoryBytes']+value['parentMemoryBytes']>value['processMemoryBytes']
            or value['httpBaseMemoryBytes']+value['httpChildMemoryBytes']>value['httpMemoryBytes']):
        c.fail('DOCUMENT_RESOURCE_PARTITION_INVALID','One finite installed HTTP/document/parent memory envelope required.',503)
    return deepcopy(value)


def selection_purpose(request,source,entry,policy,*,explicit_hints=()):
    goals=[];parts=[]
    for row in request['rows']:
        if row['rowId'] not in source['rowIds']:continue
        parts.append({'rowId':row['rowId'],'partText':row['partText']})
        for goal in row['goals']:
            if goal['field'] in policy['structuralGoalFields'] and 'DOCUMENT' in goal['materialClasses']:
                goals.append({'rowId':row['rowId'],'goalId':goal['goalId'],'field':goal['field']})
    addressed=any(hint['physicalPage']==entry['physicalPage'] for hint in explicit_hints)
    return {'physicalPage':entry['physicalPage'],'purpose':'TECHNICAL_CONTENT' if addressed and goals else 'DOCUMENT_SEARCH',
        'goalRefs':goals,'rowParts':parts,'evidenceRefs':[hint['evidenceRef'] for hint in explicit_hints if hint['physicalPage']==entry['physicalPage']]}


def native_structure_evidence(checkpoint_ref,page,purpose,policy):
    """Source observations only prioritize collection; no product matching claim."""
    if not page['examined'] or not purpose['goalRefs']:return None
    tokens=page['tokens'];signals=[]
    requested={item['partText'] for item in purpose['rowParts'] if item['partText']}
    headings={goal['field'].casefold() for goal in purpose['goalRefs']}
    for token in tokens:
        raw=token['rawText']
        if raw in requested:
            signals.append({'kind':'EXACT_REQUESTED_PART_TEXT','tokenRefs':[token['tokenId']],'rawText':raw})
        if raw.rstrip(':').casefold() in headings:
            signals.append({'kind':'STRUCTURAL_GOAL_HEADING','tokenRefs':[token['tokenId']],'rawText':raw})
    index_only=any(token['rawText'].strip().casefold() in ('index','contents') for token in tokens[:20])
    if index_only and not any(signal['kind']=='STRUCTURAL_GOAL_HEADING' for signal in signals):return None
    if purpose['purpose']!='TECHNICAL_CONTENT' and not signals:return None
    return {'kind':'NATIVE_TEXT_RELATIONS_UNASSESSED','checkpointRef':deepcopy(checkpoint_ref),
        'physicalPage':page['physicalPage'],'selectionPurpose':'TECHNICAL_CONTENT','goalRefs':deepcopy(purpose['goalRefs']),
        'signals':signals,'purposePolicySha256':c.digest(policy)}
