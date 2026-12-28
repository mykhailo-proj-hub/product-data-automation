"""Shared acquired-byte statuses; membership alone never proves authority."""

ACQUIRED_MATERIAL_STATUSES = frozenset({
    'ACQUIRED', 'ACQUIRED_READER_PENDING', 'ACQUIRED_METADATA_VERIFIED_READER_PENDING',
})
