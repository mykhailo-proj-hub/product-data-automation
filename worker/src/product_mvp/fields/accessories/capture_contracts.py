"""Stable serialized manufacturer capture contract identifiers and limits."""
import re

VERSION = "ACCESSORIES_CR006_V30"



METHOD = VERSION + ":manufacturer_table"



MAX_SOURCE = 8 * 1024 * 1024



SHA = re.compile(r"[0-9a-f]{64}\Z")
