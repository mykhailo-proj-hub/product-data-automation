"""CR-006: verified frozen manufacturer observations -> reviewed candidate list.

Explicit tables and bounded native HTML profiles retain independent proof.
Unknown layouts produce REVIEW, never an empty list. Raw HTML stays in SourceArchive;
every read reparses those bytes before a stored capture can authorize review.
"""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
import json
import re

from product_mvp.adapter_contract import (
    ClaimScope, ClaimStatus, FieldEvidence, Provenance,
    part_numbers_match,
)
from product_mvp.fields.box_qty import _allowed_url, digest
from product_mvp.fields.accessories.capture_contracts import VERSION, METHOD, MAX_SOURCE, SHA
from product_mvp.fields.accessories.capture_parser import (
    HEADINGS, _Tables, _parse_table_capture, parse_capture, _parse_capture_profiles,
)
from product_mvp.fields.accessories.grammar import MARKET_CODES
from product_mvp.fields.accessories.ownership import qualified_owner, verified_owners
from product_mvp.fields.accessories.facets import VERSION as FACET_VERSION, join_markets
from product_mvp.fields.accessories.relations import (
    VERSION as RELATION_VERSION, CandidateIdentity, Direction, IncludedState,
    InclusionClaim, MarketScope, RelationClaim, SemanticGroup, SourceRole,
    resolve_candidate, SAFE_PART, WILDCARD,
)

GROUPS = {"accessory": SemanticGroup.ACCESSORIES, "accessories": SemanticGroup.ACCESSORIES,
          "compatible hosts": SemanticGroup.COMPATIBLE_HOSTS,
          "compatible host": SemanticGroup.HOST_PRODUCTS, "related": SemanticGroup.RELATED,
          "similar": SemanticGroup.SIMILAR, "recommended": SemanticGroup.RECOMMENDED,
          "variant": SemanticGroup.VARIANTS, "included": SemanticGroup.INCLUDED,
          "consumable": SemanticGroup.CONSUMABLES, "wear part": SemanticGroup.WEAR_PARTS,
          "spare part": SemanticGroup.SPARE_PARTS, "replacement part": SemanticGroup.REPLACEMENT_PARTS,
          "service part": SemanticGroup.SERVICE_PARTS, "shipping material": SemanticGroup.SHIPPING_MATERIALS}


def candidate_identity(record):
    """Strict-profile identity, not a universal manufacturer SKU grammar.

    A relation-column label alone does not prove a Part #. Require a separate
    explicit manufacturer identity from a separately located verified observation.
    Ambiguous all-word phrases and list/family tokens remain REVIEW. No repair,
    case conversion, whitespace collapse, length-based split or SKU blacklist.
    """
    token = record['candidate'].strip()
    if (not SAFE_PART.fullmatch(token) or WILDCARD.search(token)
            or all(c.isalpha() or c.isspace() for c in token)):
        return CandidateIdentity.UNVERIFIED
    proofs = record.get('identityProofs', [])
    from product_mvp.fields.accessories.order_catalog import VERSION as ORDER_CATALOG_VERSION
    return (CandidateIdentity.EXACT if any(
        (p.get('column') == 'manufacturer part #' or (p.get('column') == 'order number'
            and (p.get('orderCatalog') or {}).get('version') == ORDER_CATALOG_VERSION
            and p.get('pdfPosition') and p.get('namePosition')))
        and p.get('partNumber') == token
        and p.get('productName', '').strip() and p.get('productName', '').strip() != token
        and p.get('locator') and (p['locator'] != record['locator']
            or (p.get('sourceSha256') and record.get('sourceSha256')
                and p['sourceSha256'] != record['sourceSha256'])) for p in proofs)
        else CandidateIdentity.UNVERIFIED)


def extract_evidence(document, part_number: str) -> FieldEvidence:
    payload = parse_capture(document.body, part_number, document.final_url)
    return FieldEvidence("Accessories", payload, "Accessories capture",
                         Provenance(document.final_url, "Manufacturer source observations; exact native locators retained in capture",
                                    METHOD, document.fetched_at, document.sha256),
                         ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True,
                         "ACCESSORIES_REQUIRE_CANONICAL_REVIEW")


def verify_captures(row, source_policy, storage_root):
    """Read stored bytes in known archive roots, reparse and compare the ledger."""
    result = []
    for field in row.get("fields", []):
        if field.get("name") != "Accessories":
            continue
        from product_mvp.fields.accessories.pdf import METHOD as PDF_METHOD, verify_field as verify_pdf
        if field.get('method') == PDF_METHOD:
            verified = verify_pdf(field, row['partNumber'], storage_root, source_policy)
            result.append({'fieldSha256': digest(field), 'verified': verified,
                           'reason': 'VERIFIED_PDF_CAPTURE' if verified else 'PDF_CAPTURE_UNVERIFIED',
                           'capture': field.get('value') if verified else None})
            continue
        from product_mvp.fields.accessories.render_handoff import METHOD as RENDER_METHOD, verify_field
        if field.get('method') == RENDER_METHOD:
            resolution = verify_field(field, storage_root, source_policy)
            result.append({'fieldSha256': digest(field), 'verified': resolution is not None,
                           'reason': 'VERIFIED_RENDERED_CAPTURE' if resolution else 'RENDERED_CAPTURE_UNVERIFIED',
                           'capture': field.get('value') if resolution else None, 'renderResolution': resolution})
            continue
        reason, payload = "ACCESSORIES_CAPTURE_UNVERIFIED", None
        source_hash = str(field.get("sourceSha256") or "")
        if (field.get("method") in {METHOD, METHOD + "; review=ACCESSORIES_REQUIRE_CANONICAL_REVIEW"}
                and SHA.fullmatch(source_hash)
                and _allowed_url(field.get("sourceUrl"), source_policy)):
            root = Path(storage_root).resolve()
            path = root / "raw/merrill-runtime/blobs" / source_hash[:2] / (source_hash + ".bin")
            try:
                capture = field.get('sourceCapture') or {}
                manifest_ref = capture.get('archiveManifest', '')
                if (not re.fullmatch(r'captures/[0-9a-f]{2}/[0-9a-f]{64}\.json', manifest_ref)
                        or capture.get('sourceTier') != 'OFFICIAL' or capture.get('httpStatus') != 200
                        or capture.get('mimeType', '').split(';')[0] not in {'text/html', 'application/xhtml+xml'}
                        or capture.get('sourceUrl') != field.get('sourceUrl')):
                    raise ValueError('SOURCE_SNAPSHOT_SCOPE_INVALID')
                manifest_path = root / 'raw/merrill-runtime' / manifest_ref
                if (not manifest_path.resolve().is_relative_to(root)
                        or any(p.is_symlink() for p in (manifest_path, *manifest_path.parents) if p != root.parent)
                        or manifest_path.stat().st_size > 65536):
                    raise ValueError('UNSAFE_MANIFEST')
                manifest_body = manifest_path.read_bytes()
                manifest = json.loads(manifest_body)
                if (sha256(manifest_body).hexdigest() != manifest_path.stem
                        or manifest.get('source_sha256') != source_hash
                        or manifest.get('final_url') != field['sourceUrl']
                        or manifest.get('status_code') != 200
                        or manifest.get('content_type', '').split(';')[0] not in {'text/html', 'application/xhtml+xml'}):
                    raise ValueError('SOURCE_MANIFEST_MISMATCH')
                if (not path.resolve().is_relative_to(root)
                        or any(p.is_symlink() for p in (path, *path.parents) if p != root.parent)
                        or path.stat().st_size > MAX_SOURCE):
                    raise ValueError("UNSAFE_ARCHIVE")
                body = path.read_bytes()
                payload = parse_capture(body, row["partNumber"], field['sourceUrl'])
                if sha256(body).hexdigest() == source_hash and payload == field.get("value"):
                    reason = "VERIFIED_FROZEN_CAPTURE"
            except (OSError, ValueError, KeyError, TypeError):
                pass
        result.append({"fieldSha256": digest(field), "verified": reason == "VERIFIED_FROZEN_CAPTURE",
                       "reason": reason, "capture": payload})
    return result


def resolve(row, source_policy):
    fields = [f for f in row.get("fields", []) if f.get("name") == "Accessories"]
    context = {"version": VERSION, "relationVersion": RELATION_VERSION, "facetVersion": FACET_VERSION,
               "partNumber": row.get("partNumber"), "identityStatus": row.get("identityStatus"),
               "rowRunStatus": row.get("rowRunStatus"), "sourceSha256": row.get("sourceSha256"),
               "sources": fields, "verified": row.get("accessoriesVerifiedCaptures"),
               "sourcePolicy": source_policy, "input": row.get("inputAccessories")}
    if 'accessoriesCollection' in row:
        context.update(collection=row['accessoriesCollection'], collectionGate=row.get('accessoriesCollectionGate'))
    ledger, source_observations, ownership_proofs, pagination_proofs, render_resolutions = [], [], [], [], []
    model_proofs, candidate_identity_proofs, inclusion_derivations, relationship_derivations = [], [], [], []

    def outcome(status, reason, value=None):
        proof = {"version": VERSION, "contextSha256": digest(context), "value": value,
                 "status": status, "ledger": ledger, "sources": fields, 'ownershipProofs': ownership_proofs,
                 'paginationProofs': pagination_proofs, 'renderResolutions': render_resolutions,
                 'modelBindings': model_proofs, 'candidateIdentityBindings': candidate_identity_proofs,
                 'inclusionDerivations': inclusion_derivations, 'relationshipDerivations': relationship_derivations}
        raw = row.get("inputAccessories", {}).get("value") if isinstance(row.get("inputAccessories"), dict) else None
        return {"status": status, "reason": reason, "value": value, "ledger": ledger,
                "proof": proof, "proofSha256": digest(proof), "inputValue": raw,
                "sourceObservations": source_observations,
                "modelBindings": model_proofs,
                "candidateIdentityBindings": candidate_identity_proofs,
                "inclusionDerivations": inclusion_derivations,
                "relationshipDerivations": relationship_derivations,
                "discrepancy": raw not in (None, "") and value is not None and raw != value}

    if row.get("identityStatus") != "EXACT" or row.get("rowRunStatus") != "SUCCEEDED":
        return outcome("REVIEW", "EXACT_COMPLETED_IDENTITY_REQUIRED")
    from product_mvp.fields.accessories.market import configured_market, apply_project_market
    try:
        configured_market(source_policy)
    except ValueError:
        return outcome('REVIEW', 'PROJECT_MARKET_CONTEXT_INVALID')
    checked = row.get("accessoriesVerifiedCaptures") or []
    if not fields or len(checked) != len(fields):
        return outcome("REVIEW", "ACCESSORIES_CAPTURE_MISSING")
    captures=[]
    for field, check in zip(fields, checked, strict=True):
        if (check.get("verified") is not True or check.get("fieldSha256") != digest(field)
                or not _allowed_url(field.get("sourceUrl"), source_policy)
                or check.get("capture") != field.get("value")):
            return outcome("REVIEW", "ACCESSORIES_CAPTURE_UNVERIFIED")
        capture = field["value"]
        if capture.get("version") != VERSION or capture.get("partNumber") != row["partNumber"]:
            return outcome("REVIEW", "ACCESSORIES_CAPTURE_SCOPE_CHANGED")
        captures.append((field,capture))
        source_observations.append({'sourceUrl':field['sourceUrl'],'sourceSha256':field['sourceSha256'],
            'profile':capture.get('profile'),'role':capture.get('captureRole','PRIMARY'),
            'status':capture['status'],'issues':capture.get('issues',[]),
            'identities':capture.get('identities',[]),'inclusions':capture.get('inclusions',[]),
            'native':capture.get('nativeObservations'), 'pdf':capture.get('pdfObservations'),
            'manufacturer':capture.get('manufacturerObservations')})

    # Retain every raw observation in the public proof; only replace its semantic
    # contribution using a freshly verified, section-bound rendered resolution.
    superseded = set()
    for check in checked:
        proof = check.get('renderResolution')
        if not proof:
            continue
        originals = [(f, c) for f, c in captures if f['sourceUrl'] == proof['originalSourceUrl']
                     and f['sourceSha256'] == proof['originalSourceSha256']
                     and digest(c) == proof['originalCaptureSha256']]
        if not originals or proof['partNumber'] != row['partNumber']:
            return outcome('REVIEW', 'RENDERED_ORIGINAL_CAPTURE_REQUIRED')
        render_resolutions.append(proof)
        superseded.add((proof['originalSourceUrl'], proof['originalSourceSha256']))
    captures = [(f, c) for f, c in captures if (f['sourceUrl'], f['sourceSha256']) not in superseded]
    for observation in source_observations:
        observation['renderResolutionLinks'] = [p['renderCaptureSha256'] for p in render_resolutions
            if p['originalSourceUrl'] == observation['sourceUrl'] and p['originalSourceSha256'] == observation['sourceSha256']]
    from product_mvp.fields.accessories.pagination import resolutions, OBLIGATION
    page_resolutions = resolutions(captures, row['partNumber'], source_policy)
    pagination_proofs = list({digest(p): p for p in page_resolutions.values()}.values())
    owners, ownership_proofs, ownership_issues = verified_owners(source_policy, captures)
    identities=[(p,f) for f,c in captures for p in c.get('identities',[])]
    inclusion_proofs=[(p,f) for f,c in captures for p in c.get('inclusions',[])]
    groups, empties, unresolved, semantic_conflicts = {}, [], [], []
    for issue in ownership_issues:
        (semantic_conflicts if issue.endswith('_CONFLICT') else unresolved).append(issue)

    def owner(field, manufacturer=''):
        return qualified_owner(field['sourceUrl'], manufacturer, owners)

    def same_authority(left_url, right_url):
        return qualified_owner(left_url, '', owners) == qualified_owner(right_url, '', owners)

    from product_mvp.fields.accessories.trumpf import model_bindings, candidate_identity_bindings
    model_proofs.extend(model_bindings(captures, row['partNumber'], owner))
    candidate_identity_proofs.extend(candidate_identity_bindings(captures, owner))
    from product_mvp.fields.accessories.trumpf_forms import derive as derive_inclusions
    derived_inclusions = derive_inclusions(captures, model_proofs, candidate_identity_proofs)
    inclusion_derivations.extend(p for p,f in derived_inclusions)
    inclusion_proofs.extend(derived_inclusions)
    from product_mvp.fields.accessories.trumpf_relations import derive as derive_relations
    derived_relations = derive_relations(captures, model_proofs, candidate_identity_proofs)
    relationship_derivations.extend(r['relationshipDerivation'] for r, f in derived_relations)

    directed = [(edge, field) for field, capture in captures if capture['status'] == 'COMPLETE'
                for edge in capture.get('directionalEdges', []) if edge['status'] == 'VERIFIED'
                and edge['requestedBase'] == row['partNumber'] and edge['object'] == row['partNumber']]
    complete_primary=False
    for field, capture in captures:
        role=capture.get('captureRole','PRIMARY')
        if 'MARKET_SOURCE_CONFLICT' in (capture.get('nativeObservations') or {}).get('issues', []):
            semantic_conflicts.append('MARKET_SOURCE_CONFLICT')
        if 'CONFLICTING_EXACT_ROW_CONDITIONS' in capture.get('issues', []):
            semantic_conflicts.append('CONFLICTING_EXACT_ROW_CONDITIONS')
        remaining_issues = list(capture.get('issues') or [])
        if (field['sourceUrl'], field['sourceSha256']) in page_resolutions:
            remaining_issues = [i for i in remaining_issues if i != OBLIGATION]
        complete_primary |= role == 'PRIMARY' and (capture['status'] == 'COMPLETE' or (
            not remaining_issues and (field['sourceUrl'], field['sourceSha256']) in page_resolutions))
        if capture.get("status") != "COMPLETE":
            unresolved.extend(remaining_issues if capture.get('issues') else ["INCOMPLETE_CAPTURE"])
        for original in [*capture.get("records", []),
                         *(r for r, f in derived_relations if f is field)]:
            # Joined proof is a derived ledger, never written into native payload.
            record, facet_conflicts = join_markets(original, field, captures, owner)
            semantic_conflicts.extend(facet_conflicts)
            record, project_market_conflicts = apply_project_market(record, source_policy)
            semantic_conflicts.extend(project_market_conflicts)
            applicability = record.get('applicabilityProof') or {}
            effective_scope = record.get('scope', 'EXACT_VARIANT')
            if (effective_scope == 'FAMILY_SERIES'
                    and applicability.get('rule') == 'EXPLICIT_SERIES_MEMBERSHIP_AND_ALL_MODELS_V1'
                    and applicability.get('status') == 'DERIVED'
                    and applicability.get('base') == row['partNumber']
                    and applicability.get('membership', {}).get('part') == row['partNumber']
                    and applicability.get('membership', {}).get('series') == applicability.get('series')
                    and applicability.get('headingLocator') and applicability.get('membership', {}).get('locator')):
                effective_scope = 'EXACT_VARIANT'
            record['sourceSha256']=field['sourceSha256']
            candidate_owner = owner(field, record.get('candidateManufacturer', ''))
            record['qualifiedIdentity'] = {'authorityType': candidate_owner[0], 'manufacturerOrHost': candidate_owner[1],
                                           'partNumber': record['candidate'].strip()}
            record['identityProofs']=[{**p,'sourceUrl':f['sourceUrl'],'sourceSha256':f['sourceSha256']}
                for p,f in identities if p['partNumber']==record['candidate'].strip()
                and owner(f, p.get('manufacturer', '')) == candidate_owner
                and (f['sourceSha256'] != field['sourceSha256'] or p['locator'] != record['locator'])]
            # Order columns prove an identifier for named markets, not a
            # globally neutral product. Identity joins cannot drop that scope.
            order_proofs = [p for p in record['identityProofs'] if p.get('orderCatalog')]
            if order_proofs:
                label = {'US': 'US', 'UK': 'GB'}.get(record['baseMarket'])
                record['orderMarketProofs'] = order_proofs
                if len({p['productName'] for p in order_proofs}) > 1:
                    unresolved.append('ORDER_CATALOG_IDENTITY_AMBIGUOUS')
                order_scopes = {}
                for proof in order_proofs:
                    key = (proof['sourceUrl'], proof['sourceSha256'], proof['productName'], proof['orderCatalog']['section'])
                    group = order_scopes.setdefault(key, set())
                    group.update(proof['orderCatalog']['marketLabels'])
                record['orderMarketApplicability'] = {
                    'rule': 'EXACT_ORDER_CATALOG_NAMED_COLUMN_UNION_V1', 'requestedLabel': label,
                    'scopes': [{'sourceUrl': k[0], 'sourceSha256': k[1], 'productName': k[2],
                                'section': k[3], 'marketLabels': sorted(v)} for k,v in order_scopes.items()]}
                from product_mvp.fields.accessories.order_market import resolve_order_market
                regional = resolve_order_market(record, order_proofs)
                record['orderMarketResolution'] = regional
                if regional['status'] == 'CONFLICT':
                    semantic_conflicts.append('ORDER_CATALOG_MARKET_CONFLICT')
                elif regional['status'] == 'OUTSIDE_NAMED_MARKET':
                    # Explicit complete row selects another order for this named
                    # market. Preserve the candidate and all parents in ledger.
                    record['conditions'] = [*record.get('conditions', []), {
                        'kind':'MARKET_EXCEPT', 'markets':[record['baseMarket']],
                        'locator': 'derived:' + regional['rule'], 'proof':regional}]
                elif not label or any(label not in labels for labels in order_scopes.values()):
                    unresolved.append('ORDER_CATALOG_MARKET_APPLICABILITY_UNVERIFIED')
                elif (not record['candidateMarket'] and not record.get('marketScope')
                      and record.get('projectMarketProof')):
                    # Every independent exact order scope includes this named
                    # column. This proves this market, never global neutrality.
                    record['candidateMarket'] = record['baseMarket']
                    record['marketScope'] = 'SPECIFIC'
                    record['orderMarketApplicability']['filledCandidateMarket'] = record['baseMarket']
            quote = record["quote"]
            source = {"source_url": field["sourceUrl"], "source_sha256": field["sourceSha256"],
                      "excerpt": str(quote) + " @ " + record["locator"]}
            candidate = record["candidate"]
            if candidate.casefold() == "none" and record["relation"] == "no accessories":
                empties.append(record); continue
            group = GROUPS.get(record["relation"], SemanticGroup.UNKNOWN)
            if group == SemanticGroup.ACCESSORIES and ({record["heading"]} | set(record.get('sectionHeadings', []))) & {
                "consumables", "wear parts", "spare parts", "replacement parts", "service parts",
                "product includes", "scope of delivery", "shipping materials", "variants",
            }:
                semantic_conflicts.append("HEADING_RELATION_CONFLICT")
            direction = Direction.ACCESSORY_FOR_BASE
            if group == SemanticGroup.HOST_PRODUCTS:
                direction = Direction.BASE_FOR_ACCESSORY
            if 'direction' in record:
                direction = Direction(record['direction'])
            direction_parents = [(edge, f) for edge, f in directed
                                 if edge['subject'] == record['candidate'] and owner(f) == candidate_owner]
            if (group == SemanticGroup.UNKNOWN and direction == Direction.UNKNOWN
                    and record.get('sourceRole') == 'BASE_PRODUCT' and effective_scope == 'EXACT_VARIANT'
                    and record['heading'].casefold() in {'works with', 'this product works with', 'product works with', 'compatible with'}
                    and direction_parents):
                # Keep the original UNKNOWN observation; resolve only its direction
                # through exact independent typed A->B evidence, not a guessed role.
                group, direction = SemanticGroup.ACCESSORIES, Direction.ACCESSORY_FOR_BASE
                edge, parent = direction_parents[0]
                record['directionResolutionProof'] = {'rule': 'EXACT_CANDIDATE_PAGE_RESOLVES_WORKS_WITH_V1',
                    'originalRelation': record['relation'], 'originalDirection': record['direction'],
                    'originalLocator': record['locator'], 'originalSourceSha256': field['sourceSha256'],
                    'parentSourceUrl': parent['sourceUrl'], 'parentSourceSha256': parent['sourceSha256'],
                    'edge': edge}
            market = record["candidateMarket"]
            conditions = record.get('conditions', [])
            compatibility = {c['compatible'] for c in conditions if c['kind'] == 'COMPATIBILITY' and c['base'] == row['partNumber']}
            applicability = [c['members'] for c in conditions if c['kind'] == 'APPLIES_TO']
            only = [set(c['markets']) for c in conditions if c['kind'] == 'MARKET_ONLY']
            excluded = set().union(*(set(c['markets']) for c in conditions if c['kind'] == 'MARKET_EXCEPT'))
            allowed = set.intersection(*only) if only else set()
            if len(compatibility) > 1 or (only and not allowed - excluded):
                semantic_conflicts.append('CONFLICTING_EXACT_ROW_CONDITIONS')
            # A supported exact row restriction can prove applicability in the
            # explicitly stated current market. This is SPECIFIC, not neutral,
            # and never overrides an explicit unknown/conflicting market label.
            if not market and (only or excluded) and record['baseMarket'] in MARKET_CODES:
                if (not only or record['baseMarket'] in allowed) and record['baseMarket'] not in excluded:
                    market = record['baseMarket']
                    record['marketApplicabilityProof'] = {
                        'rule': 'EXPLICIT_ROW_MARKET_CONSTRAINTS', 'market': market,
                        'parentLocators': [c['locator'] for c in conditions if c['kind'] in {'MARKET_ONLY', 'MARKET_EXCEPT'}],
                        'sourceSha256': field['sourceSha256'], 'sourceUrl': field['sourceUrl']}
            neutral = (record.get('marketScope') == 'NEUTRAL'
                       or market.casefold() in {"neutral", "all markets"})
            rel = RelationClaim(row["partNumber"], candidate, row["partNumber"], candidate,
                                direction, SourceRole(record.get('sourceRole','COMPATIBILITY_MATRIX')), group,
                                ClaimScope.EXACT_VARIANT if effective_scope == 'EXACT_VARIANT' else ClaimScope.FAMILY_SERIES, **source,
                                candidate_identity=candidate_identity(record),
                                market_scope=MarketScope.NEUTRAL if neutral else MarketScope.SPECIFIC,
                                compatible=next(iter(compatibility)) if len(compatibility) == 1 else None,
                                applicable=all(row['partNumber'] in group for group in applicability) if applicability else None,
                                allowed_markets=tuple(sorted(allowed)), excluded_markets=tuple(sorted(excluded)),
                                candidate_market=market, market_proof_excerpt=str(quote),
                                relationship_base_market=record['baseMarket'])
            included = {"yes": IncludedState.INCLUDED, "included": IncludedState.INCLUDED,
                        "no": IncludedState.NOT_INCLUDED, "not included": IncludedState.NOT_INCLUDED,
                        "sold separately": IncludedState.NOT_INCLUDED}.get(record["included"], IncludedState.UNKNOWN)
            key = (candidate_owner, candidate.strip())
            data = groups.setdefault(key, {"relations": [], "inclusions": [], "markets": set(), "records": []})
            data["relations"].append(rel)
            # No statement != an explicit UNKNOWN claim. An independent exact
            # NOT_INCLUDED source can fill a missing observation, never override
            # an actual contradictory/uncertain source statement.
            if record.get('hasInclusionEvidence', True):
                inc = InclusionClaim(row["partNumber"], candidate, row["partNumber"], candidate,
                    rel.claim_scope, included, **source, source_policy_approved=True)
                data["inclusions"].append(inc)
            data["markets"].add(record["baseMarket"]); data["records"].append(record)
            if any(word in record["productType"].casefold() for word in ("software", "license", "subscription", "certificate")):
                unresolved.append("PRODUCT_ELIGIBILITY_UNRESOLVED")
    for proof, field in inclusion_proofs:
        candidate=proof.get('candidate')
        if not candidate or not part_numbers_match(proof.get('base',''),row['partNumber']):
            continue  # Name-only and other-variant observations stay diagnostic.
        matches = [data for (candidate_owner, part), data in groups.items() if part == candidate.strip()
                   and any(same_authority(r.source_url, field['sourceUrl']) for r in data['relations'])]
        if len(matches) > 1:
            unresolved.append('INCLUSION_QUALIFIED_IDENTITY_AMBIGUOUS')
            continue
        for data in matches:
            data['inclusions'].append(InclusionClaim(row['partNumber'],candidate,proof['base'],candidate,
                ClaimScope.EXACT_VARIANT if proof.get('scope')=='EXACT_VARIANT' else ClaimScope.FAMILY_SERIES,
                IncludedState(proof['state']),field['sourceUrl'],field['sourceSha256'],
                str(proof['quote'])+' @ '+proof['locator'],source_policy_approved=True))
    if not complete_primary:
        unresolved.append('COMPLETE_PRIMARY_RELATION_CAPTURE_REQUIRED')
    values, holds = [], list(semantic_conflicts)
    markets = {m.strip().casefold() for data in groups.values() for m in data['markets'] if m.strip()}
    if len(markets) > 1:
        holds.append('BASE_MARKET_CONFLICT')
    for data in groups.values():
        if len({m.strip().casefold() for m in data['markets'] if m.strip()}) > 1:
            holds.append("BASE_MARKET_CONFLICT")
        decision = resolve_candidate(tuple(data["relations"]), tuple(data["inclusions"]),
                                     current_part=row["partNumber"], identity_status="EXACT")
        ledger.append({**asdict(decision), "records": data["records"]})
        if decision.classification == "HOLD":
            holds.append(decision.reason)
        elif decision.classification == "REVIEW":
            unresolved.append(decision.reason)
        elif decision.classification == "PRELIMINARY_CANDIDATE":
            values.append(decision.candidate_part_for_proposal)
    if len(values) != len(set(values)):
        unresolved.append('QUALIFIED_IDENTITY_OUTPUT_COLLISION')
    if empties and values:
        holds.append("EMPTY_VS_ACCESSORIES_CONFLICT")
    if holds:
        return outcome("HOLD", ",".join(sorted(set(holds))))
    from product_mvp.fields.accessories.collection_binding import current_collection_gate
    if not current_collection_gate(row):
        unresolved.append('ACCESSORIES_COLLECTION_UNVERIFIED_OR_INCOMPLETE')
    if unresolved:
        return outcome("REVIEW", ",".join(sorted(set(unresolved))))
    if not values and not empties and not ledger:
        return outcome("REVIEW", "EMPTY_CAPTURE_NOT_PROVEN")
    return outcome("RESOLVED", "CONFIRMED_EMPTY" if not values else "EXACT_ACCESSORIES_RESOLVED", ",".join(values))


def reviewed_resolution(report, row):
    """Always rebuild, then require the current DB-backed S decision and no veto."""
    decision = resolve(row, report.get("sourcePolicy"))
    targets, events = report.get("reviewTargets", {}), report.get("currentDecisions", {})
    accepted, veto = [], False
    for key, event in events.items():
        target = targets.get(key, {})
        if target.get("rowId") not in (None, row["rowId"]):
            continue
        relevant = target.get("kind") in {"RUN", "ROW"} or target.get("label") == "Accessories"
        if relevant and event.get("action") in {"REJECT", "STOP", "CORRECT"}:
            veto = True
        if (target.get("kind") == "ACCESSORIES" and target.get("rowId") == row["rowId"]
                and target.get("canApprove") and target.get("value") == decision["value"]
                and target.get("proofSha256") == decision["proofSha256"]
                and event.get("action") == "APPROVE"
                and event.get("revisionSha256") == report.get("reviewRevision")):
            accepted.append(event["decisionId"])
    if decision["status"] != "RESOLVED" or not accepted or veto:
        raise ValueError("ACCESSORIES_CURRENT_REVIEW_REQUIRED")
    return decision["value"], {"method": "FINAL_ACCESSORIES", "sources": decision["proof"]["sources"],
                                "accessoriesProof": decision["proof"], "decisionIds": accepted}


def reviewed_output(report, row):
    """Review authorizes a proposal, never permission to overwrite customer input."""
    proposal, proof = reviewed_resolution(report, row)
    cell = row.get('inputAccessories') or {}
    preserve = preserve_input(cell)
    return (cell['value'] if preserve else proposal), {**proof,
        'outputAction': 'PRESERVE_INPUT' if preserve else 'FILL_BLANK',
        'proposedValue': proposal, 'inputSnapshot': cell}


def preserve_input(cell):
    # Whitespace, formula/error and typed nonblank cells are not blank permission.
    return cell.get('value') != '' or cell.get('valueType') not in (None, 'blank')
