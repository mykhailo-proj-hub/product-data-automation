from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum


class RowState(StrEnum):
    RECEIVED = "RECEIVED"
    INPUT_VALIDATED = "INPUT_VALIDATED"
    SEARCHING = "SEARCHING"
    CANDIDATE_FOUND = "CANDIDATE_FOUND"
    IDENTITY_REVIEW = "IDENTITY_REVIEW"
    SOURCE_LOCKED = "SOURCE_LOCKED"
    EXTRACTED = "EXTRACTED"
    AI_DRAFTED = "AI_DRAFTED"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    READY_FOR_QA = "READY_FOR_QA"
    READY = "READY"
    EXPORTED = "EXPORTED"
    NEEDS_SOURCE = "NEEDS_SOURCE"
    AMBIGUOUS = "AMBIGUOUS"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    HOLD = "HOLD"
    SKIPPED_WITH_APPROVAL = "SKIPPED_WITH_APPROVAL"


class Gate(StrEnum):
    SCHEMA_LOCK = "SCHEMA_LOCK"
    IDENTITY = "IDENTITY"
    SOURCE = "SOURCE"
    CONTENT = "CONTENT"
    CLASSIFICATION_MEASURES = "CLASSIFICATION_MEASURES"
    MEDIA_DOCS = "MEDIA_DOCS"
    ROW_QA = "ROW_QA"
    EXPORT = "EXPORT"


MAIN_STATES: tuple[RowState, ...] = (
    RowState.RECEIVED,
    RowState.INPUT_VALIDATED,
    RowState.SEARCHING,
    RowState.CANDIDATE_FOUND,
    RowState.IDENTITY_REVIEW,
    RowState.SOURCE_LOCKED,
    RowState.EXTRACTED,
    RowState.AI_DRAFTED,
    RowState.HUMAN_REVIEW,
    RowState.READY_FOR_QA,
    RowState.READY,
    RowState.EXPORTED,
)

SIDE_STATES: frozenset[RowState] = frozenset(
    {
        RowState.NEEDS_SOURCE,
        RowState.AMBIGUOUS,
        RowState.VALIDATION_FAILED,
        RowState.HOLD,
        RowState.SKIPPED_WITH_APPROVAL,
    }
)

ALLOWED_TRANSITIONS: frozenset[tuple[RowState, RowState]] = frozenset(
    {
        *zip(MAIN_STATES[:-1], MAIN_STATES[1:], strict=True),
        *(
            (state, side)
            for state in MAIN_STATES[:-1]
            for side in (
                RowState.NEEDS_SOURCE,
                RowState.AMBIGUOUS,
                RowState.VALIDATION_FAILED,
                RowState.HOLD,
            )
        ),
        (RowState.NEEDS_SOURCE, RowState.SEARCHING),
        (RowState.AMBIGUOUS, RowState.IDENTITY_REVIEW),
        (RowState.VALIDATION_FAILED, RowState.EXTRACTED),
        (RowState.VALIDATION_FAILED, RowState.AI_DRAFTED),
        (RowState.VALIDATION_FAILED, RowState.HUMAN_REVIEW),
        (RowState.HOLD, RowState.INPUT_VALIDATED),
        (RowState.HOLD, RowState.IDENTITY_REVIEW),
        (RowState.HOLD, RowState.HUMAN_REVIEW),
        (RowState.HUMAN_REVIEW, RowState.SKIPPED_WITH_APPROVAL),
        (RowState.READY_FOR_QA, RowState.SKIPPED_WITH_APPROVAL),
    }
)


def transition_allowed(current: RowState, target: RowState) -> bool:
    """Return True for idempotence or an explicitly declared safe transition."""

    return current == target or (current, target) in ALLOWED_TRANSITIONS


def assert_part_number_unchanged(original: str, candidate: str) -> None:
    """Part numbers are immutable, including whitespace and letter case."""

    if original != candidate:
        raise ValueError("Part # must remain byte-for-byte unchanged")


@dataclass(frozen=True, slots=True)
class MissingPhotoDecision:
    image_value: str | None
    images_value: str | None
    row_state: RowState
    metadata_code: str
    create_physical_asset: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def decide_missing_photo(
    *,
    allowed_search_completed: bool,
    exact_photo_found: bool,
    access_or_download_error: bool,
) -> MissingPhotoDecision:
    """Apply the employer-approved customer-owned placeholder policy."""

    if exact_photo_found:
        raise ValueError("Missing-photo policy cannot be used when an exact photo exists")

    if access_or_download_error or not allowed_search_completed:
        return MissingPhotoDecision(
            image_value=None,
            images_value=None,
            row_state=RowState.NEEDS_SOURCE,
            metadata_code="PHOTO_SEARCH_INCOMPLETE",
            create_physical_asset=False,
        )

    return MissingPhotoDecision(
        image_value="Photo_Coming_Soon.png",
        images_value="",
        row_state=RowState.HUMAN_REVIEW,
        metadata_code="MISSING_ALLOWED",
        create_physical_asset=False,
    )


def workflow_contract() -> dict[str, object]:
    return {
        "main_states": [state.value for state in MAIN_STATES],
        "side_states": sorted(state.value for state in SIDE_STATES),
        "gates": [gate.value for gate in Gate],
        "allowed_transitions": sorted(
            {f"{source.value}->{target.value}" for source, target in ALLOWED_TRANSITIONS}
        ),
        "ready_is_deterministic": True,
        "autonomous_final_writeback": False,
    }
