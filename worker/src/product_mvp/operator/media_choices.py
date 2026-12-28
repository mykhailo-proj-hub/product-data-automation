"""Local verified media proposals. Role/byte equality never grants approval."""
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
import re
from threading import Lock

from product_mvp.fields.value_format import MEDIA_NAMES, MEDIA_NAMES_V2
from product_mvp.evidence.pdf_read_scope import open_pdf, parsed_pdf_value, pdf_sha256
from product_mvp.operator.source_binding import _BindingScope

VERSION = 'MEDIA_PROPOSALS_V2_NAMES'
DOCUMENT_ROLE_VERSION = 'PDF_TITLE_ROLE_V2'


def document_role(body, sha):
    if pdf_sha256(body) != sha:
        return None
    return deepcopy(parsed_pdf_value(body, DOCUMENT_ROLE_VERSION, lambda: _document_role(body, sha)))


_COVER_PARSER_VERSION = 'PDF_COVER_LINES_V1'
_COVER_LIMIT = 32
_COVERS = OrderedDict()
_COVER_LOCK = Lock()


def _document_role(body, sha):
    import fitz
    # Match current bytes before accessing parsed cover observations.
    if sha256(body).hexdigest() != sha:
        return None
    key = (sha, fitz.VersionBind, _COVER_PARSER_VERSION)
    with _COVER_LOCK:
        cover = _COVERS.get(key)
        if cover is not None:
            _COVERS.move_to_end(key)
    if cover is None:
        cover = _read_cover(body)
        if cover is None:
            return None
        lines, links = cover
        if len(lines) + len(links) <= 256 and sum(len(text) for _, text in lines) <= 16384:
            with _COVER_LOCK:
                _COVERS[key] = cover
                _COVERS.move_to_end(key)
                if len(_COVERS) > _COVER_LIMIT:
                    _COVERS.popitem(last=False)
    try:
        lines, links = cover
        if not lines:
            return None
        titles = {'specification sheet':'SpecificationSheet', 'data sheet':'SpecificationSheet',
                  'user manual':'ManualsTutorials', 'installation instructions':'ManualsTutorials'}
        bbox, title = lines[0]
        role = titles.get(' '.join(title.split()).casefold())
        links = tuple(fitz.Rect(rect) for rect in links)
        linked = lambda box: any(fitz.Rect(box).intersects(rect) for rect in links)
        observed_roles = {titles[' '.join(text.split()).casefold()] for box,text in lines
                          if not linked(box) and ' '.join(text.split()).casefold() in titles}
        if not role or linked(bbox) or observed_roles != {role}:
            return None
        return {'version':DOCUMENT_ROLE_VERSION, 'suggestedRole':role, 'sourceSha256':sha,
                'locator':{'page':1, 'bbox':list(bbox)}, 'title':title}

    except (ValueError, RuntimeError):
        return None


def _read_cover(body):
    import fitz
    try:
        with open_pdf(body) as doc:
            if not len(doc) or doc.needs_pass:
                return None
            # Bounded title profile: the first visible text line of page one,
            # not a later mention/link to another document.
            page = doc[0]
            links = tuple(tuple(fitz.Rect(link['from'])) for link in page.get_links()
                          if link.get('from') is not None)
            lines = []
            for block in page.get_text('dict')['blocks']:
                for line in block.get('lines', []):
                    if line['bbox'][1] <= page.rect.height * .25:
                        text = ''.join(s['text'] for s in line['spans']).strip()
                        if text:
                            lines.append((tuple(line['bbox']), text))
            lines.sort(key=lambda item: (item[0][1], item[0][0]))
            return tuple(lines), links
    except (ValueError, RuntimeError):
        return None


def media_proposals(report, root):
    from product_mvp.operator.source_review import source_options
    from product_mvp.operator.photo_selection import restored_for_manual_selection
    from product_mvp.evidence.media import asset_body
    from product_mvp.fields.value_format import ExportBlocked
    choices, previews = [], []
    allowed = {c['fieldName'] for c in report.get('inputColumns', []) if c.get('selection') == 'yes'
               and c.get('canPropose') and not c.get('immutable') and c.get('automation') not in {'M','PRESERVE'}}
    for row in report.get('rows', []):
        _, approved, _, eligible = source_options(report, row)
        refs, roles, gallery, unread = [], [], [], set()
        targets = report.get('reviewTargets', {})
        by_position = {targets[ref]['position']:ref for ref in approved
                       if targets.get(ref, {}).get('kind') == 'ASSET'} if eligible else {}
        for index, asset in enumerate(row.get('assets', [])):
            view = {'rowId':row['rowId'], 'assetIndex':index, 'asset':deepcopy(asset), 'status':'REVIEW'}
            previews.append(view)
            matching = [ref for ref,a in approved.items() if all(a.get(k) == asset.get(k)
                        for k in ('sha256','filename','sourceUrl','byteSize','mimeType'))]
            ref = matching[0] if len(matching) == 1 and eligible else None
            try:
                kind = 'pdf' if asset.get('mimeType') == 'application/pdf' else 'image'
                body = asset_body(root, {**asset, 'kind':kind})
            except (KeyError, OSError, ValueError, ExportBlocked):
                view['reason'] = 'VERIFIED_LOCAL_BYTES_REQUIRED'
                # A selection without this approved file would look complete.
                own = by_position.get(index)
                if (own or ref) and asset.get('mimeType') == 'application/pdf':
                    unread.add('Datasheets')
                elif own and asset.get('role') == 'GALLERY_IMAGE' and not restored_for_manual_selection(report, own):
                    unread.add('Images')
                continue
            if kind == 'pdf':
                suggestion = document_role(body, asset['sha256'])
                view['roleProposal'] = suggestion
                if suggestion and ref and 'Datasheets' in allowed:
                    refs.append(ref); roles.append(suggestion['suggestedRole'])
            elif (ref and asset.get('role') == 'GALLERY_IMAGE' and 'Images' in allowed
                  and not restored_for_manual_selection(report, ref)):
                gallery.append(ref)
            view['reason'] = 'FINAL_REVIEW_REQUIRED' if ref else 'APPLICABILITY_APPROVAL_REQUIRED'
        if refs and 'Datasheets' not in unread:
            choices.append({'rowId':row['rowId'],'field':'Datasheets','kind':'MEDIA','refs':refs,'roles':roles})
        if gallery and 'Images' not in unread:
            choices.append({'rowId':row['rowId'],'field':'Images','kind':'MEDIA','refs':gallery})
    return {'version':VERSION, 'choices':prepare_media_choices(report, root, choices, naming=MEDIA_NAMES), 'assets':previews,
            'readyForExport':False}


def prepare_media_choices(report, root, choices, *, inherited_keys=(), naming=MEDIA_NAMES_V2, copies=None, _binding_scope=None):
    from product_mvp.operator.source_review import source_options, binding
    from product_mvp.evidence.media import asset_body
    from product_mvp.fields.value_format import ExportBlocked
    from product_mvp.operator.source_review import digest
    from product_mvp.operator.photo_selection import reject_excluded_choices
    binding_scope = _binding_scope if _binding_scope is not None else _BindingScope(report)
    reject_excluded_choices(report, choices)
    output = deepcopy(choices)
    for row in report.get('rows', []):
        _, assets, _, eligible = source_options(report, row)
        if not eligible:
            continue
        selected = [c for c in output if c.get('rowId') == row['rowId'] and c.get('kind') == 'MEDIA']
        primary = next((c for c in selected if c.get('field') == 'Image' and len(c.get('refs', [])) == 1
                        and (c.get('rowId'),c.get('field')) not in inherited_keys), None)
        cache = {}
        def verified(ref):
            if ref not in cache:
                a = assets.get(ref)
                try:
                    if not a: return None
                    asset_body(root, {**a, 'kind':'pdf' if a.get('mimeType') == 'application/pdf' else 'image'})
                    cache[ref] = a
                except (KeyError, OSError, ValueError, ExportBlocked):
                    return None
            return cache[ref]
        primary_asset = verified(primary['refs'][0]) if primary else None
        for c in selected:
            if c.get('field') not in {'Images','Datasheets'} or not isinstance(c.get('refs'), list):
                continue
            old = c.get('mediaPreparation', {})
            old = old if isinstance(old, dict) else {}
            refs = list(c['refs'])
            roles = c.get('roles', [])
            if (not isinstance(roles, list) or any(not isinstance(r, str) for r in refs)
                    or any(not isinstance(r, str) for r in roles)):
                continue
            roles = list(roles)
            if old.get('version') == VERSION and old.get('outputRefs') == refs and old.get('outputRoles') == roles:
                refs, roles = old['inputRefs'], old['inputRoles']
            if c['field'] == 'Datasheets' and len(roles) != len(refs):
                continue
            items = [verified(ref) for ref in refs]
            if not items or any(a is None for a in items):
                continue
            # Do not erase a rejected, unapproved or differently scoped twin.
            linked_primary = primary_asset if (c.get('rowId'),c.get('field')) not in inherited_keys else None
            involved = items + ([linked_primary] if linked_primary else [])
            hashes = {a['sha256'] for a in involved}
            approved_positions = {report.get('reviewTargets', {}).get(ref, {}).get('position') for ref in assets
                                  if report.get('reviewTargets', {}).get(ref, {}).get('kind') == 'ASSET'}
            if any(a.get('sha256') in hashes and i not in approved_positions for i,a in enumerate(row.get('assets', []))):
                continue
            if any(len({digest({k:a.get(k) for k in ('claimScope','applicability','partNumber')})
                        for a in row.get('assets', []) if a.get('sha256') == sha}) > 1 for sha in hashes):
                continue
            if c['field'] == 'Datasheets' and any(len({a.get('role') for a in row.get('assets', [])
                    if a.get('sha256') == sha and a.get('role') not in {None,'OTHER'}}) > 1 for sha in hashes):
                continue
            if c['field'] == 'Datasheets' and any(len({role for a,role in zip(items, roles) if a['sha256'] == sha}) > 1 for sha in hashes):
                continue
            kept, kept_roles, seen = [], [], set()
            if c['field'] == 'Images' and linked_primary:
                seen.add((linked_primary['sha256'],linked_primary['mimeType'],None))
            for i,(ref,a) in enumerate(zip(refs,items)):
                role = roles[i] if c['field'] == 'Datasheets' else None
                key = (a['sha256'], a['mimeType'], role)
                if key in seen: continue
                seen.add(key); kept.append(ref)
                if role: kept_roles.append(role)
            c['refs'] = kept
            if c['field'] == 'Datasheets': c['roles'] = kept_roles
            role_proofs = [document_role(asset_body(root, {**a,'kind':'pdf'}), a['sha256']) for a in items] if c['field'] == 'Datasheets' else []
            c['mediaPreparation'] = {'version':VERSION, 'sourceBinding':binding_scope.get(report, binding),
                'inputRefs':refs, 'inputRoles':roles, 'outputRefs':kept, 'outputRoles':kept_roles,
                'allSourceRefs':list(dict.fromkeys(refs + (primary['refs'] if c['field'] == 'Images' and linked_primary else []))),
                'roleProposals':role_proofs, 'sourcesSha256':digest(involved)}
    # Allocate across the complete proposal scope in the same row/field order
    # used by export. Source selectors and source asset metadata remain intact.
    from product_mvp.fields.value_format import media_output_name
    from product_mvp.operator.photo_work import naming_sha
    allocated = {}
    for row in report.get('rows', []):
        _, assets, _, eligible = source_options(report, row)
        selected = [c for c in output if c.get('rowId') == row['rowId'] and c.get('kind') == 'MEDIA']
        for c in sorted(selected, key=lambda c: {'Image':0,'Images':1,'Datasheets':2}.get(c.get('field'),3)):
            previous = c.get('mediaPreparation', {})
            previous = previous if isinstance(previous, dict) else {}
            if isinstance(previous, dict):
                previous.pop('outputNames', None)
                previous.pop('namingPolicyVersion', None)
            refs = c.get('refs')
            if not eligible or c.get('field') not in {'Image','Images','Datasheets'} or not isinstance(refs,list):
                continue
            try:
                items = [assets[ref] for ref in refs]
                if c['field'] == 'Image' and len(items) != 1:
                    continue
                names = []
                for index, (ref, asset) in enumerate(zip(refs,items),1):
                    asset_body(root,{**asset,'kind':'pdf' if c['field']=='Datasheets' else 'image'})
                    basename = media_output_name(row['partNumber'],asset['filename'],c['field'],naming_sha(copies,row['rowId'],asset),allocated,index=index,mime_type=asset['mimeType'],policy=naming)
                    names.append({'sourceRef':ref,'sourceFilename':asset['filename'],'sha256':asset['sha256'],'basename':basename})
                if c['field'] == 'Image':
                    previous = {'version':VERSION,'sourceBinding':binding_scope.get(report, binding),'inputRefs':refs,'inputRoles':[],
                        'outputRefs':refs,'outputRoles':[],'allSourceRefs':refs,'roleProposals':[], 'sourcesSha256':digest(items)}
                if previous.get('version') != VERSION:
                    continue
                previous.update(namingPolicyVersion=naming,outputNames=names)
                c['mediaPreparation'] = previous
            except (KeyError, OSError, ValueError, TypeError):
                continue
    return output


SOURCE_MEDIA_VERSION = 'APPROVED_SOURCE_MEDIA_NAMES_V1'


def inherited_media_choices(report, explicit):
    """Project only unambiguous, independently approved source media selections."""
    import json
    from product_mvp.operator.source_review import source_options
    from product_mvp.fields.value_format import media_references
    selected = {(c.get('rowId'),c.get('field')) for c in explicit}
    inherited = []
    for row in report.get('rows', []):
        if row.get('rowLeaveEmpty', {}).get('valid') is True:
            continue
        facts, assets, _, eligible = source_options(report,row)
        if not eligible:
            continue
        for field in ('Image','Images','Datasheets'):
            if (row['rowId'],field) in selected:
                continue
            sources = {ref:f for ref,f in facts.items() if f.get('name') == field}
            if len(sources) != 1 or not isinstance(next(iter(sources.values())).get('value'),str):
                continue
            value = next(iter(sources.values())).get('value')
            try:
                refs = media_references({field:value})
                if not refs:
                    continue
                chosen, roles = [], []
                documents = json.loads(value) if field == 'Datasheets' else {}
                for filename,kind in refs.items():
                    matches = [ref for ref,a in assets.items() if a.get('filename') == filename
                        and a.get('validationStatus') == 'VALID'
                        and (a.get('mimeType') == 'application/pdf') == (kind == 'pdf')]
                    if len(matches) != 1:
                        raise ValueError('Ambiguous approved source asset')
                    chosen.append(matches[0])
                    if field == 'Datasheets':
                        roles.append(next(role for role,names in documents.items() if filename in names))
                choice = {'rowId':row['rowId'],'field':field,'kind':'MEDIA','refs':chosen,
                          'sourceFieldRefs':sorted(sources)}
                if field == 'Datasheets':
                    choice['roles'] = roles
                inherited.append(choice)
            except (KeyError, ValueError, TypeError, StopIteration):
                continue
    return inherited


def inherited_media_proof(report, choice, explicit, inherited, replay=None, *, copies=None, _binding_scope=None):
    """Revalidate source authority and deterministic naming without reading bytes.

    Physical verification stays in pre-final preparation and package_entries.
    This replay never chooses a replacement source or changes a final value.
    """
    import json
    from product_mvp.operator.source_review import source_options, binding, digest
    from product_mvp.fields.value_format import media_output_name
    from product_mvp.evidence.images import POLICY as IMAGE_POLICY
    from product_mvp.operator.photo_work import naming_sha
    from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
    binding_scope = _binding_scope if _binding_scope is not None else _BindingScope(report)
    naming = choice['mediaPreparation'].get('namingPolicyVersion')
    # Reuse only within one immutable planning call, never across revisions.
    if replay is None: replay = {}
    all_choices = [*explicit,*inherited]
    if not replay:
        recipes = {(c['rowId'],c['field']):c for c in inherited_media_choices(report,explicit)}
        rows = {r['rowId']:source_options(report,r) for r in report['rows']}
        allocated = {}; names_by_field = {}
        for source_row in report['rows']:
            _,current_assets,_,_ = rows[source_row['rowId']]
            selected = [c for c in all_choices if c.get('rowId') == source_row['rowId'] and c.get('kind') == 'MEDIA']
            for selected_choice in sorted(selected,key=lambda c:{'Image':0,'Images':1,'Datasheets':2}.get(c.get('field'),3)):
                names = []
                for index,ref in enumerate(selected_choice['refs'],1):
                    asset = current_assets[ref]
                    basename = media_output_name(source_row['partNumber'],asset['filename'],selected_choice['field'],
                        naming_sha(copies,source_row['rowId'],asset),allocated,index=index,mime_type=asset['mimeType'],policy=naming)
                    names.append({'sourceRef':ref,'sourceFilename':asset['filename'],'sha256':asset['sha256'],'basename':basename})
                names_by_field[(source_row['rowId'],selected_choice['field'])] = names
        replay.update(recipes=recipes,rows=rows,names=names_by_field)
    recipe = replay['recipes'][(choice['rowId'],choice['field'])]
    row = next(r for r in report['rows'] if r['rowId'] == choice['rowId'])
    facts,assets,_,eligible = replay['rows'][row['rowId']]
    if not eligible or choice.get('sourceFieldRefs') != recipe['sourceFieldRefs']:
        raise ValueError('Source field authority changed')
    items = [assets[ref] for ref in recipe['refs']]
    field = choice['field']; roles = recipe.get('roles',[])
    kept,kept_roles,seen = [],[],set()
    for index,(ref,asset) in enumerate(zip(recipe['refs'],items)):
        role = roles[index] if field == 'Datasheets' else None
        key = (asset['sha256'],asset['mimeType'],role)
        if key not in seen:
            seen.add(key); kept.append(ref)
            if role: kept_roles.append(role)
    prep = choice['mediaPreparation']
    involved = items
    source_refs = list(dict.fromkeys(recipe['refs']))
    expected = {'version':VERSION,'sourceBinding':binding_scope.get(report, binding),'inputRefs':recipe['refs'],
        'inputRoles':roles,'outputRefs':kept,'outputRoles':kept_roles,'allSourceRefs':source_refs,
        'sourcesSha256':digest(involved),'namingPolicyVersion':naming}
    if choice['refs'] != kept or choice.get('roles',[]) != kept_roles or any(prep.get(k) != v for k,v in expected.items()):
        raise ValueError('Inherited source selection changed')
    expected_names = replay['names'].get((choice['rowId'],choice['field']))
    if expected_names is None or prep.get('outputNames') != expected_names:
        raise ValueError('Inherited output name changed')
    names = [n['basename'] for n in expected_names]
    if field == 'Image': value = names[0]
    elif field == 'Images': value = ','.join(names)
    else:
        grouped = {}
        for name,role in zip(names,kept_roles): grouped.setdefault(role,[]).append(name)
        value = json.dumps(grouped,ensure_ascii=False)
    source_fields = [facts[ref] for ref in recipe['sourceFieldRefs']]
    proof = {'method':'FINAL_MEDIA','sourceBinding':binding_scope.get(report, binding),
        'sourceUrl':source_fields[0].get('sourceUrl'),'sourceSha256':source_fields[0].get('sourceSha256'),
        'decisionIds':list(dict.fromkeys(decision for f in source_fields for decision in f.get('decisionIds',[]))),
        'sources':[assets[ref] for ref in source_refs],'mediaPreparation':deepcopy(prep),
        'sourceMediaProjection':{'version':SOURCE_MEDIA_VERSION,'sourceFieldRefs':recipe['sourceFieldRefs'],
            'sourceFields':[facts[ref] for ref in recipe['sourceFieldRefs']]},'textPolicyVersion':TEXT_POLICY_VERSION}
    if field in {'Image','Images'}: proof['imagePolicy'] = IMAGE_POLICY.copy()
    return value,proof
