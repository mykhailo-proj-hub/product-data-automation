"""Owner-approved placeholder for seven AL30 rows with no usable photo."""

from product_mvp.inputs.al30_scope import PROJECT, RUN, in_al30_scope, is_729_handoff


AUTHORIZATION = 'OWNER_PHOTO_PLACEHOLDER_0512'
PLACEHOLDER = 'Photo_Coming_Soon.png'
BLANK_SHA = '58f57128f9442e2646d6a61fbb322677a207507b6e51176b566bae3e9e245b50'
REASONS = {
    '2004-RA':'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED',
    'TIM-2000-10':'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED',
    'RV-1':'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED',
    'DEF-57':'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED',
    'TIM-181':'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED',
    'DEF-100AH':'NO_IMAGE_CANDIDATE',
    'TIM-2000-2A1':'RETAINED_IMAGE_BLANK',
}


def owner_photo(base, row, choice, approved_assets):
    if (not in_al30_scope(base, row) or row.get('identityStatus') != 'EXACT'
            or row.get('status') in {'HOLD','REJECTED','STOPPED'}
            or choice != {'rowId':row['rowId'],'field':'Image','kind':'OWNER_MISSING_PHOTO'}
            or any(asset.get('mimeType','').startswith('image/') for asset in approved_assets.values())):
        raise ValueError('OWNER_PHOTO_OUTSIDE_AL30_SCOPE')
    part = row['partNumber']
    reason = REASONS.get(part)
    if is_729_handoff(base) and reason not in {'NO_IMAGE_CANDIDATE', 'RETAINED_IMAGE_BLANK'}:
        raise ValueError('OWNER_PHOTO_IMAGE_AVAILABLE_OR_EVIDENCE_CHANGED')
    images = [asset for asset in row.get('assets',()) if asset.get('mimeType','').startswith('image/')]
    source_jobs = [job.get('output',{}) for job in (row.get('emptySourceRoute') or {}).get('jobs',())
                   if job.get('stage') == 'SOURCE_CAPTURE']
    if len(source_jobs) != 1 or not reason:
        raise ValueError('OWNER_PHOTO_EVIDENCE_REQUIRED')
    capture = source_jobs[0]
    if reason == 'RETAINED_IMAGE_BLANK':
        allowed = len(images)==1 and images[0].get('sha256')==BLANK_SHA
    elif reason == 'NO_IMAGE_CANDIDATE':
        allowed = not images and capture.get('candidateCount') == 0
    else:
        allowed = not images and reason in capture.get('reasonCodes',())
    if not allowed:
        raise ValueError('OWNER_PHOTO_IMAGE_AVAILABLE_OR_EVIDENCE_CHANGED')
    return PLACEHOLDER, {'kind':'CUSTOMER_OWNED_PLACEHOLDER','authorization':AUTHORIZATION,
                         'reason':reason,'reasonCode':reason,'partNumber':part,
                         'searchComplete':False,'sourceVerified':False}
