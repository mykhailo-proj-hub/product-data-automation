"""Validate a reviewed physical estimate without treating it as source evidence."""

from copy import deepcopy
from decimal import Decimal
import re

from product_mvp.fields.measurements.policy import FIELDS


KIND = 'ESTIMATE'
FINAL_METHOD = 'FINAL_ESTIMATE'
CONFIDENCE = {'low', 'very_low', 'medium', 'high'}
DECIMAL = re.compile(r'[0-9]{1,16}(?:\.[0-9]{1,10})?\Z')


def validate_estimate(field, value, proof):
    keys = {'kind','interval','basis','confidence','evidencePartNumbers','unit','sourceVerified'}
    optional = {'reason','conflictingReadings'}
    unit = 'lb' if field == 'Weight' else 'in'
    if (field not in FIELDS or not isinstance(proof, dict) or not keys <= proof.keys() <= keys | optional
            or proof['kind'] != KIND or proof['sourceVerified'] is not False or proof['unit'] != unit):
        raise ValueError('ESTIMATE_PROVENANCE_INVALID')
    basis, confidence, parts = (proof[name] for name in ('basis','confidence','evidencePartNumbers'))
    if (not isinstance(basis,str) or not 1 <= len(basis.strip()) <= 2000 or not isinstance(confidence,str)
            or confidence not in CONFIDENCE or not isinstance(parts,list) or not 1 <= len(parts) <= 30
            or any(not isinstance(part,str) or not 1 <= len(part.strip()) <= 120 for part in parts)
            or len(set(parts)) != len(parts)):
        raise ValueError('ESTIMATE_BASIS_REQUIRED')
    interval = proof['interval']
    if (not isinstance(interval,list) or len(interval) != 2 or
            any(not isinstance(raw,str) or not DECIMAL.fullmatch(raw) for raw in [value,*interval])):
        raise ValueError('ESTIMATE_INTERVAL_REQUIRED')
    low, high = map(Decimal,interval)
    if not (0 < low <= Decimal(value) <= high):
        raise ValueError('ESTIMATE_INTERVAL_INVALID')
    reason, readings = proof.get('reason'), proof.get('conflictingReadings')
    if optional & proof.keys():
        if reason != 'SOURCE_CONFLICT_RESOLVED_AS_ESTIMATE' or not isinstance(readings,list) or len(readings) != 2:
            raise ValueError('ESTIMATE_CONFLICT_READINGS_REQUIRED')
        if any(not isinstance(reading,dict) or not all(isinstance(reading.get(key),str) and reading[key].strip()
                   for key in ('value','unit','sourceUrl','sourceSha256'))
               or not re.fullmatch('[a-f0-9]{64}',reading['sourceSha256']) for reading in readings):
            raise ValueError('ESTIMATE_CONFLICT_PROVENANCE_INVALID')
    return deepcopy(proof)
