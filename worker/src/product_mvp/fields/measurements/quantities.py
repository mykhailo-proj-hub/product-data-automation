"""Exact bounded quantity arithmetic and stable weight-evidence serialization."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, localcontext
from fractions import Fraction

from product_mvp.fields.measurements.policy import source_number, canonical_unit, RATIOS
from product_mvp.fields.measurements.policy import decimal_text as _decimal_text


def decimal_text(value):
    if isinstance(value, Fraction):
        with localcontext() as ctx:
            ctx.prec = 90
            value = Decimal(value.numerator) / Decimal(value.denominator)
    return _decimal_text(value)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def interval(raw, kind):
    """Bounded source quantities; units are explicit, no guessed density/zeros."""
    if isinstance(raw, dict):
        if set(raw) not in ({'value', 'unit'}, {'value', 'unit', 'min', 'max'}):
            raise ValueError('INVALID_QUANTITY')
        unit = str(raw['unit']).strip().casefold()
        vals = [raw.get('min', raw['value']), raw['value'], raw.get('max', raw['value'])]
    else:
        match = re.fullmatch(r'(.+?)\s+([a-zA-Z0-9/³²^]+)', str(raw).strip())
        if not match:
            raise ValueError('EXPLICIT_UNIT_REQUIRED')
        vals, unit = [match[1]] * 3, match[2].casefold()
    unit = unit.replace('³', '3').replace('²', '2').replace('^', '')
    ratios = {
        'density': {'g/cm3': Fraction(1)/Fraction('453.59237') * Fraction('2.54')**3,
                    'kg/m3': Fraction('0.001')/Fraction('453.59237') * Fraction('2.54')**3,
                    'lb/in3': Fraction(1)},
        'volume': {'in3': Fraction(1), 'cm3': Fraction(1)/Fraction('2.54')**3,
                   'mm3': Fraction(1)/Fraction('25.4')**3, 'm3': (Fraction(100)/Fraction('2.54'))**3},
        'area': {'in2': Fraction(1), 'ft2': Fraction(144), 'cm2': Fraction(1)/Fraction('2.54')**2,
                 'm2': (Fraction(100)/Fraction('2.54'))**2},
        'linear': {'lb/in': Fraction(1), 'lb/ft': Fraction(1)/12,
                   'kg/m': Fraction(1)/Fraction('0.45359237')*Fraction('0.0254'),
                   'g/m': Fraction(1)/Fraction('453.59237')*Fraction('0.0254')},
        'areal': {'lb/in2': Fraction(1), 'lb/ft2': Fraction(1)/144,
                  'kg/m2': Fraction(1)/Fraction('0.45359237')*Fraction('0.0254')**2,
                  'g/m2': Fraction(1)/Fraction('453.59237')*Fraction('0.0254')**2}}
    result = []
    for val in vals:
        n = Fraction(source_number(val))
        fraction = re.fullmatch(r'(?:(\d+)\s+)?(\d+)\s*/\s*(\d+)', str(val).strip())
        if fraction:
            n = Fraction(int(fraction[1] or 0)) + Fraction(int(fraction[2]), int(fraction[3]))
        if kind in {'mass', 'length'}:
            target, numerator, denominator = RATIOS[canonical_unit(unit)]
            if target != ('lb' if kind == 'mass' else 'in'):
                raise ValueError('WRONG_QUANTITY_DIMENSION')
            n *= Fraction(numerator) / Fraction(denominator)
        else:
            if unit not in ratios.get(kind, {}):
                raise ValueError('UNKNOWN_QUANTITY_UNIT')
            n *= ratios[kind][unit]
        result.append(n)
    if not result[0] <= result[1] <= result[2]:
        raise ValueError('INVALID_QUANTITY_BOUNDS')
    return tuple(result)


def add(*items):
    return tuple(sum(x[i] for x in items) for i in range(3))


def multiply(a, b):
    return tuple(x*y for x, y in zip(a, b))


def subtract(a, b):
    return (a[0]-b[2], a[1]-b[1], a[2]-b[0])


def scaled(a, n):
    return tuple(x*n for x in a)


def component(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('id'), str) or not raw['id'].strip():
        raise ValueError('INVALID_COMPONENT')
    count = source_number(raw.get('quantity', 1))
    if count != count.to_integral_value() or count > 100000:
        raise ValueError('INVALID_COMPONENT_COUNT')
    if set(raw) <= {'id', 'quantity', 'netWeight'} and 'netWeight' in raw:
        mass = interval(raw['netWeight'], 'mass')
    elif set(raw) <= {'id', 'quantity', 'length', 'massPerLength'} and 'length' in raw and 'massPerLength' in raw:
        mass = multiply(interval(raw['length'], 'length'), interval(raw['massPerLength'], 'linear'))
    elif set(raw) <= {'id', 'quantity', 'volume', 'density'} and 'volume' in raw and 'density' in raw:
        mass = multiply(interval(raw['volume'], 'volume'), interval(raw['density'], 'density'))
    else:
        raise ValueError('UNSUPPORTED_COMPONENT_MODEL')
    return scaled(mass, Fraction(count))
