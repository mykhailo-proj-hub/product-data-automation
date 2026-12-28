"""Ephemeral binding from server D5 to the plan builder."""
import re


class _CheckedFinal(dict):
    """Local D5 binding only. No serializable owner authority."""


def bind_omissions(final, digest):
    pins = frozenset(digest([final['projectId'], final['finalVersionRef'], record])
                     for record in final['unconfirmedCells'] if record['field'] == 'Images'
                     and re.fullmatch(r'OWNER_GALLERY_OMISSION(?:_[0-9]+)?', record['reason']))
    if pins:
        final = _CheckedFinal(final)
        final.owner_pins = pins
    return final


def matches(final, record, digest):
    return (isinstance(final, _CheckedFinal)
            and digest([final['projectId'], final['finalVersionRef'], record]) in final.owner_pins)
