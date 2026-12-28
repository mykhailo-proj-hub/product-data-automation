"""CR-006 preliminary relationship classification; never a final field decision.

The collector must supply direction and semantic group as separate evidence.
This module does not infer either from an unscoped ``Works with`` label.
"""

from dataclasses import dataclass
from enum import StrEnum
import re
from urllib.parse import urlsplit

from product_mvp.adapter_contract import ClaimScope, part_numbers_match


VERSION = "ACCESSORY_RELATIONS_CR006_V7"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
WILDCARD = re.compile(r"\*|\.{2,}|…|(?i:xx)|(?i:^x$)|(?<=\d)[xX](?=[A-Za-z])")
SAFE_PART = re.compile(r"[^,;\x00-\x1f\x7f]+\Z")


class Direction(StrEnum):
    ACCESSORY_FOR_BASE = "ACCESSORY_FOR_BASE"
    BASE_FOR_ACCESSORY = "BASE_FOR_ACCESSORY"
    UNKNOWN = "UNKNOWN"


class SourceRole(StrEnum):
    BASE_PRODUCT = "BASE_PRODUCT"
    CANDIDATE_ACCESSORY = "CANDIDATE_ACCESSORY"
    COMPATIBILITY_MATRIX = "COMPATIBILITY_MATRIX"
    UNKNOWN = "UNKNOWN"


class CandidateIdentity(StrEnum):
    EXACT = "EXACT"
    UNVERIFIED = "UNVERIFIED"


class MarketScope(StrEnum):
    NEUTRAL = "NEUTRAL"
    SPECIFIC = "SPECIFIC"
    UNKNOWN = "UNKNOWN"


class IncludedState(StrEnum):
    INCLUDED = "INCLUDED"
    NOT_INCLUDED = "NOT_INCLUDED"
    UNKNOWN = "UNKNOWN"


class SemanticGroup(StrEnum):
    ACCESSORIES = "ACCESSORIES"
    COMPATIBLE_HOSTS = "COMPATIBLE_HOSTS"
    RELATED = "RELATED"
    SIMILAR = "SIMILAR"
    RECOMMENDED = "RECOMMENDED"
    VARIANTS = "VARIANTS"
    INCLUDED = "INCLUDED"
    CONSUMABLES = "CONSUMABLES"
    WEAR_PARTS = "WEAR_PARTS"
    SPARE_PARTS = "SPARE_PARTS"
    REPLACEMENT_PARTS = "REPLACEMENT_PARTS"
    SERVICE_PARTS = "SERVICE_PARTS"
    HOST_PRODUCTS = "HOST_PRODUCTS"
    SHIPPING_MATERIALS = "SHIPPING_MATERIALS"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class RelationClaim:
    base_part: str
    candidate_part: str
    observed_base_part: str
    observed_candidate_part: str
    direction: Direction
    source_role: SourceRole
    semantic_group: SemanticGroup
    claim_scope: ClaimScope
    source_url: str
    source_sha256: str
    excerpt: str
    candidate_identity: CandidateIdentity = CandidateIdentity.UNVERIFIED
    market_scope: MarketScope = MarketScope.UNKNOWN
    candidate_market: str = ""
    market_proof_excerpt: str = ""
    relationship_base_market: str | None = None
    compatible: bool | None = None
    applicable: bool | None = None
    allowed_markets: tuple[str, ...] = ()
    excluded_markets: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreliminaryDecision:
    classification: str  # PRELIMINARY_CANDIDATE, EXCLUDED, or REVIEW
    reason: str
    claim: RelationClaim  # Retain every source and rejected candidate for audit.
    candidate_part_for_proposal: str | None = None


@dataclass(frozen=True, slots=True)
class InclusionClaim:
    """An upstream-approved exact current-SKU package/sellable-unit claim."""

    base_part: str
    candidate_part: str
    observed_base_part: str
    observed_candidate_part: str
    claim_scope: ClaimScope
    state: IncludedState
    source_url: str
    source_sha256: str
    excerpt: str
    source_policy_approved: bool = False


@dataclass(frozen=True, slots=True)
class CandidateDecision:
    """Candidate-level synthesis; still not S approval or a complete field list."""

    classification: str  # PRELIMINARY_CANDIDATE, EXCLUDED, REVIEW, HOLD
    reason: str
    candidate_part_for_proposal: str | None
    relation_decisions: tuple[PreliminaryDecision, ...]
    inclusion_claims: tuple[InclusionClaim, ...]


def classify(
    claim: RelationClaim, *, current_part: str, identity_status: str,
    current_market: str | None = None,
) -> PreliminaryDecision:
    """Classify one claim without approving evidence, market, or final output."""
    def result(classification: str, reason: str) -> PreliminaryDecision:
        token = claim.candidate_part.strip() if classification == "PRELIMINARY_CANDIDATE" else None
        return PreliminaryDecision(classification, reason, claim, token)

    if identity_status != "EXACT" or not part_numbers_match(claim.base_part, current_part):
        return result("REVIEW", "CURRENT_BASE_IDENTITY_UNVERIFIED")
    if not claim.candidate_part.strip() or part_numbers_match(claim.candidate_part, current_part):
        return result("EXCLUDED", "SELF_REFERENCE_OR_EMPTY_CANDIDATE")
    try:
        url = urlsplit(claim.source_url)
    except ValueError:
        return result("REVIEW", "RELATION_PROVENANCE_INCOMPLETE")
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username
            or not SHA256.fullmatch(claim.source_sha256) or not claim.excerpt.strip()):
        return result("REVIEW", "RELATION_PROVENANCE_INCOMPLETE")
    if (not part_numbers_match(claim.observed_base_part, current_part)
            or not part_numbers_match(claim.observed_candidate_part, claim.candidate_part)):
        return result("REVIEW", "RELATION_EXACT_PART_MISMATCH")
    if claim.claim_scope != ClaimScope.EXACT_VARIANT:
        return result("REVIEW", "SERIES_APPLICABILITY_UNVERIFIED")
    token = claim.candidate_part.strip()
    if not SAFE_PART.fullmatch(token) or WILDCARD.search(token):
        return result("REVIEW", "CANDIDATE_PART_NOT_EXACT_TOKEN")
    if claim.candidate_identity != CandidateIdentity.EXACT:
        return result("REVIEW", "CANDIDATE_IDENTITY_UNVERIFIED")
    if any(value is not None and type(value) is not bool for value in (claim.compatible, claim.applicable)):
        return result('REVIEW', 'MALFORMED_ROW_CONDITIONS')
    from product_mvp.fields.accessories.grammar import MARKET_CODES
    if any(not isinstance(values, tuple) or any(not isinstance(v, str) or v not in MARKET_CODES for v in values)
           for values in (claim.allowed_markets, claim.excluded_markets)):
        return result('REVIEW', 'MALFORMED_ROW_CONDITIONS')
    if claim.applicable is False:
        return result('EXCLUDED', 'OUTSIDE_EXPLICIT_EXACT_APPLICABILITY')
    if claim.compatible is False:
        return result('EXCLUDED', 'EXPLICITLY_INCOMPATIBLE')
    if claim.allowed_markets or claim.excluded_markets:
        market = current_market if current_market is not None else claim.relationship_base_market
        if market not in MARKET_CODES:
            return result('REVIEW', 'MARKET_CONTEXT_MISSING')
        if market in claim.excluded_markets or (claim.allowed_markets and market not in claim.allowed_markets):
            return result('EXCLUDED', 'OUTSIDE_EXPLICIT_MARKET_APPLICABILITY')

    exclusions = {
        SemanticGroup.RELATED: "RELATED_NOT_ACCESSORY",
        SemanticGroup.SIMILAR: "SIMILAR_NOT_ACCESSORY",
        SemanticGroup.RECOMMENDED: "RECOMMENDED_WITHOUT_ACCESSORY_PROOF",
        SemanticGroup.VARIANTS: "VARIANT_NOT_ACCESSORY",
        SemanticGroup.INCLUDED: "INCLUDED_IN_SELLABLE_UNIT",
        SemanticGroup.CONSUMABLES: "CONSUMABLE_NOT_ACCESSORY",
        SemanticGroup.WEAR_PARTS: "WEAR_PART_NOT_ACCESSORY",
        SemanticGroup.SPARE_PARTS: "SPARE_PART_NOT_ACCESSORY",
        SemanticGroup.REPLACEMENT_PARTS: "REPLACEMENT_PART_NOT_ACCESSORY",
        SemanticGroup.SERVICE_PARTS: "SERVICE_PART_NOT_ACCESSORY",
        SemanticGroup.HOST_PRODUCTS: "HOST_PRODUCT_NOT_ACCESSORY",
        SemanticGroup.SHIPPING_MATERIALS: "SHIPPING_MATERIAL_NOT_ACCESSORY",
    }
    if claim.semantic_group in exclusions:
        return result("EXCLUDED", exclusions[claim.semantic_group])
    if claim.direction == Direction.BASE_FOR_ACCESSORY:
        return result("EXCLUDED", "REVERSE_HOST_RELATION")
    if claim.direction != Direction.ACCESSORY_FOR_BASE:
        return result("REVIEW", "RELATION_DIRECTION_UNVERIFIED")

    valid_context = (
        (claim.source_role == SourceRole.BASE_PRODUCT
         and claim.semantic_group == SemanticGroup.ACCESSORIES)
        or (claim.source_role == SourceRole.CANDIDATE_ACCESSORY
            and claim.semantic_group == SemanticGroup.COMPATIBLE_HOSTS)
        or (claim.source_role == SourceRole.COMPATIBILITY_MATRIX
            and claim.semantic_group == SemanticGroup.ACCESSORIES)
    )
    if not valid_context:
        return result("REVIEW", "ACCESSORY_SEMANTICS_UNVERIFIED")
    if not claim.market_proof_excerpt.strip():
        return result("REVIEW", "MARKET_APPLICABILITY_UNVERIFIED")
    if claim.market_scope == MarketScope.SPECIFIC:
        # An external canonical input may be supplied explicitly; otherwise the
        # claim can use only its own quoted base market, never a sibling claim.
        market = current_market if current_market is not None else claim.relationship_base_market
        if not market or not market.strip() or not claim.candidate_market.strip():
            return result("REVIEW", "MARKET_CONTEXT_MISSING")
        if market.strip().casefold() != claim.candidate_market.strip().casefold():
            return result("REVIEW", "MARKET_MISMATCH")
    elif claim.market_scope != MarketScope.NEUTRAL:
        return result("REVIEW", "MARKET_APPLICABILITY_UNVERIFIED")
    return result("PRELIMINARY_CANDIDATE", "EXACT_DIRECTIONAL_RELATION")


def _valid_inclusion(claim: InclusionClaim, *, base: str, candidate: str) -> bool:
    if not (claim.source_policy_approved is True
            and claim.claim_scope == ClaimScope.EXACT_VARIANT
            and part_numbers_match(claim.base_part, base)
            and part_numbers_match(claim.candidate_part, candidate)
            and part_numbers_match(claim.observed_base_part, base)
            and part_numbers_match(claim.observed_candidate_part, candidate)
            and SHA256.fullmatch(claim.source_sha256)
            and claim.excerpt.strip()):
        return False
    try:
        url = urlsplit(claim.source_url)
    except ValueError:
        return False
    return bool(url.scheme in {"http", "https"} and url.hostname and not url.username)


def resolve_candidate(
    relations: tuple[RelationClaim, ...], inclusion_claims: tuple[InclusionClaim, ...],
    *, current_part: str, identity_status: str, current_market: str | None = None,
) -> CandidateDecision:
    """Merge one candidate's exact claims without creating final/field-level approval.

    Absence of an included-item claim is not evidence of NOT_INCLUDED. Conflicting
    exact package claims HOLD; generic RELATED labels are not a contradiction.
    """
    decisions = tuple(classify(item, current_part=current_part,
                               identity_status=identity_status,
                               current_market=current_market) for item in relations)

    def result(status: str, reason: str, token: str | None = None) -> CandidateDecision:
        return CandidateDecision(status, reason, token, decisions, inclusion_claims)

    if not relations:
        return result("REVIEW", "NO_RELATION_CLAIMS")
    if identity_status != 'EXACT':
        return result('REVIEW', 'CURRENT_BASE_IDENTITY_UNVERIFIED')
    candidate = relations[0].candidate_part
    if (not candidate.strip()
            or any(not part_numbers_match(item.candidate_part, candidate) for item in relations)
            or any(not part_numbers_match(item.candidate_part, candidate)
                   for item in inclusion_claims)):
        return result("REVIEW", "MIXED_CANDIDATE_IDENTITIES")
    if any(not _valid_inclusion(item, base=current_part, candidate=candidate)
           for item in inclusion_claims):
        return result("REVIEW", "INCLUSION_PROVENANCE_UNVERIFIED")
    states = {item.state for item in inclusion_claims}
    if IncludedState.INCLUDED in states and IncludedState.NOT_INCLUDED in states:
        return result("HOLD", "CONFLICTING_EXACT_INCLUSION_CLAIMS")
    if any(item.reason in {
        "CURRENT_BASE_IDENTITY_UNVERIFIED", "RELATION_EXACT_PART_MISMATCH",
        "RELATION_PROVENANCE_INCOMPLETE", "CANDIDATE_PART_NOT_EXACT_TOKEN",
        "CANDIDATE_IDENTITY_UNVERIFIED",
    } for item in decisions):
        return result("REVIEW", "RELATION_IDENTITY_OR_PROVENANCE_UNVERIFIED")
    # Exact contradictory facts stay a conflict even while another independent
    # facet (e.g. market) is missing. Classifier REVIEW must not hide that pair.
    compatibility = {item.compatible for item in relations
                     if item.claim_scope == ClaimScope.EXACT_VARIANT
                     and type(item.compatible) is bool}
    if compatibility == {True, False}:
        return result("HOLD", "CONFLICTING_EXACT_COMPATIBILITY_CLAIMS")
    if IncludedState.INCLUDED in states:
        return result("EXCLUDED", "INCLUDED_IN_CURRENT_SELLABLE_UNIT")
    if any(item.classification == "REVIEW" for item in decisions):
        return result("REVIEW", "RELATION_CLAIM_UNRESOLVED")
    positives = [item for item in decisions if item.classification == "PRELIMINARY_CANDIDATE"]
    strong_exclusions = {
        SemanticGroup.VARIANTS, SemanticGroup.INCLUDED, SemanticGroup.CONSUMABLES,
        SemanticGroup.WEAR_PARTS, SemanticGroup.SPARE_PARTS,
        SemanticGroup.REPLACEMENT_PARTS, SemanticGroup.SERVICE_PARTS,
        SemanticGroup.HOST_PRODUCTS, SemanticGroup.SHIPPING_MATERIALS,
    }
    if positives and any(
        item.classification == "EXCLUDED"
        and (item.claim.semantic_group in strong_exclusions
             or item.reason in {"REVERSE_HOST_RELATION", 'EXPLICITLY_INCOMPATIBLE',
                                'OUTSIDE_EXPLICIT_EXACT_APPLICABILITY', 'OUTSIDE_EXPLICIT_MARKET_APPLICABILITY'}) for item in decisions
    ):
        return result("HOLD", "CONFLICTING_EXACT_RELATION_CLAIMS")
    if not positives:
        return result("EXCLUDED", "NO_ACCESSORY_RELATION")
    if IncludedState.UNKNOWN in states or states - {IncludedState.NOT_INCLUDED}:
        return result("REVIEW", "INCLUSION_STATE_UNVERIFIED")
    if IncludedState.NOT_INCLUDED not in states:
        return result("REVIEW", "NOT_INCLUDED_NOT_PROVEN")
    return result("PRELIMINARY_CANDIDATE", "EXACT_RELATION_AND_NOT_INCLUDED",
                  positives[0].candidate_part_for_proposal)
