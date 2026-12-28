"""Shared physical-number policy. Raw evidence is never rounded in place."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re

POLICY = {'version': 'PRODUCT_MEASUREMENTS_2_1_V1', 'weightDecimals': 2,
          'dimensionDecimals': 1, 'rounding': 'ROUND_HALF_UP',
          'zeroAfterRounding': 'REVIEW', 'weightUnit': 'lb', 'dimensionUnit': 'in'}
FIELDS = ('Weight', 'Length', 'Width', 'Height')
PARSER_VERSION = 'PHYSICAL_NUMBER_PARSER_V4_UNICODE_FRACTIONS'
UNICODE_FRACTIONS = {'¼': '0.25', '½': '0.5', '¾': '0.75', '⅛': '0.125',
                     '⅜': '0.375', '⅝': '0.625', '⅞': '0.875'}
# Exact ratios avoid inconsistent kg constants and double rounding.
RATIOS = {'lb': ('lb', '1', '1'), 'lbs': ('lb', '1', '1'),
          'kg': ('lb', '1', '0.45359237'), 'g': ('lb', '1', '453.59237'),
          'oz': ('lb', '1', '16'), 'in': ('in', '1', '1'), 'inch': ('in', '1', '1'),
          'inches': ('in', '1', '1'), '"': ('in', '1', '1'),
          'ft': ('in', '12', '1'), "'": ('in', '12', '1'),
          'cm': ('in', '1', '2.54'), 'mm': ('in', '1', '25.4'), 'm': ('in', '100', '2.54')}

UNIT_ALIASES = {
    'pound': 'lb', 'pounds': 'lb', 'ounce': 'oz', 'ounces': 'oz',
    'kilogram': 'kg', 'kilograms': 'kg', 'kgs': 'kg', 'gram': 'g', 'grams': 'g',
    'foot': 'ft', 'feet': 'ft', '″': 'in', '”': 'in', '′': 'ft', '’': 'ft',
    **{n: u for u, names in [('mm', ('millimeter', 'millimetre')),
                            ('cm', ('centimeter', 'centimetre')), ('m', ('meter', 'metre'))]
       for name in names for n in (name, name + 's')},
}


def canonical_unit(raw):
    unit = str(raw).strip().casefold().rstrip('.')
    unit = UNIT_ALIASES.get(unit, unit)
    if unit not in RATIOS:
        raise ValueError('UNKNOWN_PHYSICAL_UNIT')
    return unit


def source_number(raw):
    """Strict source notation parser; no qualifiers/ranges/thousands guesses.

    Export's number() deliberately remains strict dot-decimal. Keep raw evidence
    unchanged; normalize only a complete isolated quantity.
    """
    text = str(raw).strip()
    if len(text) > 256:
        raise ValueError('INVALID_PHYSICAL_NUMBER')
    unicode_fraction = re.fullmatch(r'(?:(\d+)\s*)?([¼½¾⅛⅜⅝⅞])', text)
    if unicode_fraction:
        whole, fraction = unicode_fraction.groups()
        with localcontext() as ctx:
            ctx.prec = 300
            return number(decimal_text(Decimal(whole or '0') + Decimal(UNICODE_FRACTIONS[fraction])))
    fraction = re.fullmatch(r'(?:(\d+)\s+)?(\d+)\s*/\s*(\d+)', text)
    if fraction:
        whole, numerator, denominator = fraction.groups()
        denominator = Decimal(denominator)
        if denominator == 0 or whole is not None and Decimal(numerator) >= denominator:
            raise ValueError('INVALID_PHYSICAL_NUMBER')
        with localcontext() as ctx:
            ctx.prec = 90
            value = Decimal(whole or '0') + Decimal(numerator) / denominator
        return number(decimal_text(value))
    # A three-digit suffix after a comma can mean a thousands separator.
    if ',' in text:
        if not re.fullmatch(r'(?:0,\d+|\d+,\d{1,2})', text):
            raise ValueError('AMBIGUOUS_DECIMAL_SEPARATOR')
        text = text.replace(',', '.')
    if text.startswith('.'):
        text = '0' + text
    return number(text)


def parse_quantity(label, raw):
    text = str(raw).strip()
    match = re.fullmatch(r'(.+?)\s*([a-zA-Z]+\.?|[\"\'″”′’])?', text)
    if not match:
        return None
    try:
        header_units = []
        for text in re.findall(r'\(([^()]+)\)', str(label)):
            try:
                header_units.append(canonical_unit(text))
            except ValueError:
                pass  # Qualifiers remain available to the semantic classifier.
        if len(set(header_units)) > 1:
            return None
        header_unit = header_units[0] if header_units else None
        unit = canonical_unit(match[2]) if match[2] else header_unit
        if unit is None or header_unit and RATIOS[header_unit][0] != RATIOS[unit][0]:
            return None
        return convert(decimal_text(source_number(match[1])), unit)
    except (ValueError, InvalidOperation):
        return None


def number(raw):
    text = str(raw).strip()
    if len(text) > 256 or not re.fullmatch(r'\d+(?:\.\d+)?', text):
        raise ValueError('INVALID_PHYSICAL_NUMBER')
    value = Decimal(text)
    if not value.is_finite() or value <= 0:
        raise ValueError('INVALID_PHYSICAL_NUMBER')
    return value


def decimal_text(value):
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def convert(raw, unit):
    value = number(raw)
    try:
        target, numerator, denominator = RATIOS[unit]
    except KeyError:
        raise ValueError('UNKNOWN_PHYSICAL_UNIT') from None
    with localcontext() as ctx:
        ctx.prec = 90
        value = value * Decimal(numerator) / Decimal(denominator)
    return {'value': decimal_text(value), 'unit': target}


def rounded(field, raw):
    if field not in FIELDS:
        raise ValueError('UNKNOWN_PHYSICAL_FIELD')
    value = number(raw)
    places = POLICY['weightDecimals'] if field == 'Weight' else POLICY['dimensionDecimals']
    with localcontext() as ctx:
        ctx.prec = 300
        output = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    if output <= 0:
        raise ValueError('POSITIVE_VALUE_ROUNDS_TO_ZERO')
    return decimal_text(output)


def precision_issue(field, raw):
    """Export checks approved values; it must not silently change them."""
    try:
        return None if number(raw) == Decimal(rounded(field, raw)) else 'PHYSICAL_PRECISION_REQUIRES_FINAL_REVIEW'
    except (ValueError, InvalidOperation) as exc:
        return str(exc) if isinstance(exc, ValueError) else 'INVALID_PHYSICAL_NUMBER'
