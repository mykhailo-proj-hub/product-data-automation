"""Explicit project market, supplied only through the approved SourcePolicy.

This is configuration, not a manufacturer assertion or a locale inference.
The existing context approval and immutable collection bind it to each run.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from product_mvp.fields.box_qty import digest
from product_mvp.fields.accessories.grammar import MARKET_CODES

VERSION = 'ACCESSORIES_PROJECT_MARKET_V1'


class AccessoriesMarket(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, populate_by_name=True)
    market: Literal['US', 'EU', 'UK', 'CA', 'AU']
    scope_source: str = Field(alias='scopeSource', min_length=1, max_length=500)

    @field_validator('scope_source')
    @classmethod
    def nonblank_reference(cls, value):
        if not value.strip() or value != value.strip():
            raise ValueError('Market requires an exact nonblank project decision reference')
        return value


def configured_market(policy):
    raw = policy.get('accessoriesMarket') if isinstance(policy, dict) else None
    if raw is None:
        return None
    return AccessoriesMarket.model_validate(raw)


def apply_project_market(original, policy):
    record = dict(original)
    market = configured_market(policy)
    if market is None or record.get('scope', 'EXACT_VARIANT') != 'EXACT_VARIANT':
        return record, []
    value = record.get('baseMarket', '')
    if value and value != market.market:
        # Explicit unknown remains unknown. A contradictory known source
        # market is not rewritten to match the convenient project setting.
        return record, ['BASE_MARKET_CONFLICT'] if value in MARKET_CODES else []
    record['projectMarketProof'] = {'rule': VERSION, 'basis': 'APPROVED_PROJECT_CONTEXT',
        'market': market.market, 'scopeSource': market.scope_source,
        'sourcePolicySha256': digest(policy), 'base': record['base'],
        'candidate': record['candidate'], 'originalBaseMarket': value,
        'originalRecordSha256': digest(original)}
    record['baseMarket'] = market.market
    return record, []
