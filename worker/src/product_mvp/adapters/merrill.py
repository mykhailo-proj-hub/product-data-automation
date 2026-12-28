from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any, Iterable
from urllib.parse import parse_qsl, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

from product_mvp.adapter_contract import (
    AssetCandidate,
    AssetKind,
    ClaimScope,
    ClaimStatus,
    DiscoveryResult,
    DiscoveryStatus,
    ExtractionResult,
    ExtractionStatus,
    FieldEvidence,
    ProductCandidate,
    Provenance,
    RenderedPageFetcher,
    SourceDocument,
    normalize_part_number,
)
from product_mvp.integrations.http import SafeHttpClient
from product_mvp.fields.box_qty import COMMERCIAL
from product_mvp.evidence.archive import SourceArchive
from product_mvp.fields.measurements.policy import convert, source_number, parse_quantity


_SPACE_RE = re.compile(r"\s+")
_PART_LABELS = frozenset({"sku", "part #", "part number", "part no", "part no."})
_PACKAGE_WORDS = frozenset(
    {"package", "packaged", "packaging", "shipping", "carton", "boxed", "box dimensions"}
)
_UNSCOPED_PAGE_PAIR_REVIEW = "UNSCOPED_PAGE_PAIR"
_UNSCOPED_PAGE_TEXT_REVIEW = "UNSCOPED_PAGE_TEXT"
_TEXT_CLAIM_REVIEW = "TEXT_CLAIMS_REQUIRE_ATOMIC_REVIEW"
_TRUNCATED_TEXT_REVIEW = "TRUNCATED_TEXT"
_MIXED_VARIANT_REVIEW = "MIXED_VARIANT_PAGE_CONTENT"
_EXACT_SOURCE_CONFLICT = "EXACT_SOURCE_CONFLICT"

_NOISE_TERMS = frozenset(
    {
        "add to cart",
        "buy now",
        "checkout",
        "contact us",
        "customer service",
        "login",
        "quote",
        "shipping calculated",
        "sign in",
    }
)
_NOISE_LABELS = frozenset(
    {
        "call us",
        "warning",
        "warnings",
        "disclaimer",
        "email",
        "login",
        "phone",
        "price",
        "quantity",
        "overall rating",
        "customer rating",
        "customer reviews",
        "reviews",
        "sale price",
        "unit price",
    }
)
_ASSET_NOISE_TERMS = frozenset(
    {
        "animated-placeholder",
        "avatar",
        "favicon",
        "icon",
        "logo",
        "megamenu",
        "newsletter",
        "payment",
        "placeholder",
        "social",
        "thumbnail",
    }
)
_RASTER_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _clean_text(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def _excerpt(value: str, limit: int = 500) -> str:
    cleaned = _clean_text(value)
    return cleaned if len(cleaned) <= limit else f"{cleaned[: limit - 1]}…"


def _looks_truncated_text(value: str) -> bool:
    """Catch common metadata/transport truncation without guessing missing text."""

    cleaned = _clean_text(value)
    if not cleaned:
        return False
    if cleaned.endswith(("…", "...")):
        return True
    if len(cleaned) in {159, 160, 255, 256, 319, 320} and re.search(
        r"[\w)-]$", cleaned, flags=re.UNICODE
    ):
        return True
    return False


def _contains_ui_or_commerce_noise(label: str, value: str) -> bool:
    if _label_key(label) in _NOISE_LABELS:
        return True
    normalized = _clean_text(f"{label} {value}").casefold()
    # A parent product-form block can look like one label/value pair while
    # concatenating several selectors and their help text. A compound technical
    # value ("Body material: Brass; seal material: PTFE") is still evidence.
    # Require two distinct *other* option labels: a positive cross-selector
    # collage shape, not a colon, keyword, or long value alone.
    key = _label_key(label)
    if key in {'material', 'hydrant type', 'bury depth'}:
        nested_options = {match.casefold() for match in re.findall(
            r'\b(material|hydrant type|bury depth)\s*:', value, flags=re.IGNORECASE)}
        if len(nested_options - {key}) >= 2:
            return True
    return any(term in normalized for term in _NOISE_TERMS)


def _asset_dedupe_key(value: str) -> str:
    parsed = urlsplit(value)
    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query)
        if key.casefold() not in {"width", "height", "crop", "format"}
    ]
    return urlunsplit(
        (
            parsed.scheme.casefold(),
            (parsed.hostname or "").casefold(),
            parsed.path,
            urlencode(query),
            "",
        )
    )


def _looks_like_ui_asset(label: str, filename: str) -> bool:
    normalized = _clean_text(f"{label} {filename}").casefold()
    return any(term in normalized for term in _ASSET_NOISE_TERMS)


def _canonical_url(value: str) -> str:
    parsed = urlsplit(value)
    return urlunsplit(
        (
            parsed.scheme.casefold(),
            (parsed.hostname or "").casefold(),
            parsed.path or "/",
            parsed.query,
            "",
        )
    )


def _url_with_variant(value: str, variant_id: int) -> str:
    parsed = urlsplit(value)
    query = [(key, item) for key, item in parse_qsl(parsed.query) if key != "variant"]
    query.append(("variant", str(variant_id)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _variant_id(value: str) -> str | None:
    variants = [item for key, item in parse_qsl(urlsplit(value).query) if key == "variant"]
    return variants[0] if len(variants) == 1 and variants[0].isdigit() else None


def _one_product_identity(candidates: Iterable[ProductCandidate]) -> bool:
    exact = tuple(item for item in candidates if item.exact)
    product_paths = {
        (
            urlsplit(item.url).scheme.casefold(),
            (urlsplit(item.url).hostname or "").casefold(),
            urlsplit(item.url).path.rstrip("/").casefold(),
        )
        for item in exact
    }
    explicit_variants = {
        variant for item in exact if (variant := _variant_id(item.url)) is not None
    }
    return bool(exact) and len(product_paths) == 1 and len(explicit_variants) <= 1


def _contains_exact_part(text: str, part_number: str) -> bool:
    haystack = normalize_part_number(text)
    needle = normalize_part_number(part_number)
    if not needle:
        return False
    # Hyphens, slashes, dots, and underscores are treated as part-number
    # characters so DEMO-001 never matches DEMO-001-X.
    pattern = rf"(?<![\w./-]){re.escape(needle)}(?![\w./-])"
    return re.search(pattern, haystack) is not None


def _parse_number(raw: str) -> float:
    return float(source_number(raw))


_NUMBER_PATTERN = r"(?:\d+\s+\d+/\d+|\d+/\d+|(?:\d+(?:[.,]\d+)?|[.,]\d+))"
_UNIT_PATTERN = (
    r"(?:inches?|in\.?|[\"″]|feet|foot|ft\.?|[′']|millimet(?:er|re)s?|mm|"
    r"centimet(?:er|re)s?|cm|met(?:er|re)s?|m)"
)
_DIMENSION_RE = re.compile(
    rf"(?P<a>{_NUMBER_PATTERN})\s*(?P<ua>{_UNIT_PATTERN})?\s*"
    rf"(?:x|×|by)\s*(?P<b>{_NUMBER_PATTERN})\s*(?P<ub>{_UNIT_PATTERN})?\s*"
    rf"(?:x|×|by)\s*(?P<c>{_NUMBER_PATTERN})\s*(?P<uc>{_UNIT_PATTERN})?",
    flags=re.IGNORECASE,
)
_WEIGHT_RE = re.compile(
    rf"(?P<value>{_NUMBER_PATTERN})\s*"
    r"(?P<unit>pounds?|lbs?\.?|ounces?|oz\.?|kilograms?|kgs?\.?|grams?|g\b)",
    flags=re.IGNORECASE,
)
_OVERALL_LENGTH_RE = re.compile(
    rf"(?P<value>{_NUMBER_PATTERN})\s*(?P<unit>{_UNIT_PATTERN})\s*overall\b",
    flags=re.IGNORECASE,
)
_MODEL_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]*-\d[A-Z0-9-]*\b")


def _unit_to_inches(value: float, unit: str) -> float:
    if not math.isfinite(value) or value <= 0:
        return float('nan')
    normalized = unit.casefold().strip().rstrip(".")
    if normalized in {'"', "″", "in", "inch", "inches"}:
        canonical = 'in'
    elif normalized in {"'", "′", "ft", "foot", "feet"}:
        canonical = 'ft'
    elif normalized in {"mm", "millimeter", "millimeters", "millimetre", "millimetres"}:
        canonical = 'mm'
    elif normalized in {"cm", "centimeter", "centimeters", "centimetre", "centimetres"}:
        canonical = 'cm'
    elif normalized in {"m", "meter", "meters", "metre", "metres"}:
        canonical = 'm'
    else:
        raise ValueError(f"Unsupported dimension unit: {unit!r}")
    return float(convert(format(Decimal(str(value)), 'f'), canonical)['value'])


def extract_dimensions(value: str) -> tuple[float, float, float] | None:
    """Return Length/Width/Height in inches, sorted from largest to smallest."""

    match = _DIMENSION_RE.search(value)
    if not match:
        return None
    units = [match.group("ua"), match.group("ub"), match.group("uc")]
    explicit = [unit for unit in units if unit]
    if not explicit:
        return None
    if len({unit.casefold().rstrip(".") for unit in explicit}) == 1:
        units = [unit or explicit[0] for unit in units]
    elif any(unit is None for unit in units):
        return None

    try:
        converted = [
            _unit_to_inches(_parse_number(match.group(name)), unit)
            for name, unit in zip(("a", "b", "c"), units, strict=True)
        ]
    except ValueError:
        return None
    if any(not math.isfinite(item) or item <= 0 for item in converted):
        return None
    ordered = sorted(converted, reverse=True)
    return ordered[0], ordered[1], ordered[2]


def extract_weight_pounds(value: str) -> float | None:
    quantity = parse_quantity('Weight', value)
    if not quantity or quantity['unit'] != 'lb':
        return None
    pounds = float(quantity['value'])
    if not math.isfinite(pounds) or pounds <= 0:
        return None
    return pounds


def _extract_overall_length_inches(value: str) -> float | None:
    match = _OVERALL_LENGTH_RE.search(value)
    if match is None:
        return None
    try:
        length = _unit_to_inches(
            _parse_number(match.group("value")), match.group("unit")
        )
    except ValueError:
        return None
    if not math.isfinite(length) or length <= 0:
        return None
    return length


def _shopify_variant_weight_pounds(data: dict[str, Any]) -> float | None:
    """Convert the Shopify Liquid variant weight (grams) to pounds."""

    if not any(key in data for key in ("option1", "option2", "option3", "metafields")):
        return None
    raw = data.get("grams")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0:
        raw = data.get("weight")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0:
        return None
    if not math.isfinite(raw):
        return None
    pounds = float(convert(format(Decimal(str(raw)), 'f'), 'g')['value'])
    if not math.isfinite(pounds) or pounds <= 0:
        return None
    # Preserve the conversion, including merchant gram-level uncertainty.
    # Rounding is a final-value transformation, never a way to hide a conflict.
    return pounds


def _structured_pack_claims(data: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted({
        (match.group(1), match.group(2).casefold())
        for key in ("name", "title")
        if isinstance(data.get(key), str)
        for match in COMMERCIAL.finditer(data[key])
    }))


def _exact_structured_conflict_fields(
    records: Iterable[_StructuredRecord],
) -> frozenset[str]:
    values: dict[str, set[str]] = {}
    conflicts: set[str] = set()

    def add(field: str, value: Any) -> None:
        if value is None:
            return
        normalized = _clean_text(str(value)).casefold()
        if normalized:
            values.setdefault(field, set()).add(normalized)

    for record in records:
        conflicts.update(record.conflict_fields)
        brand = record.data.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        add("Brand Name", brand)
        add("Model #", record.data.get("model") or record.data.get("mpn"))
        add("Weight", _shopify_variant_weight_pounds(record.data))
        pack_claims = _structured_pack_claims(record.data)
        if pack_claims:
            add("Box Qty", pack_claims)
        variant_text = " ".join(
            _clean_text(str(value))
            for value in (
                record.data.get("option3"),
                record.data.get("title"),
                record.title,
            )
            if value
        )
        add("Length", _extract_overall_length_inches(variant_text))
    conflicts.update(
        field for field, candidates in values.items() if len(candidates) > 1
    )
    return frozenset(conflicts)


@dataclass(slots=True)
class _Capture:
    tag: str
    text: list[str]
    links: list[str]


@dataclass(frozen=True, slots=True)
class _SemanticPage:
    scripts: tuple[tuple[str, str], ...]
    pairs: tuple[tuple[str, str], ...]
    blocks: tuple[tuple[str, tuple[str, ...]], ...]
    anchors: tuple[tuple[str, str], ...]
    headings: tuple[str, ...]
    metadata: tuple[tuple[str, str], ...]
    images: tuple[tuple[str, str], ...]
    document_links: tuple[tuple[str, str], ...]


class _SemanticHTMLParser(HTMLParser):
    _CONTAINERS = frozenset({"article", "li", "tr", "section", "div", "p"})
    _HIDDEN = frozenset({"style", "noscript", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[tuple[str, str]] = []
        self.pairs: list[tuple[str, str]] = []
        self.blocks: list[tuple[str, tuple[str, ...]]] = []
        self.anchors: list[tuple[str, str]] = []
        self.headings: list[str] = []
        self.metadata: list[tuple[str, str]] = []
        self.images: list[tuple[str, str]] = []
        self.document_links: list[tuple[str, str]] = []
        self._containers: list[_Capture] = []
        self._anchor: _Capture | None = None
        self._heading: _Capture | None = None
        self._script_type: str | None = None
        self._script_data: list[str] = []
        self._hidden_depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._term: list[str] | None = None
        self._definition: list[str] | None = None
        self._last_term: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        attributes = {name.casefold(): value or "" for name, value in attrs}
        if tag in self._HIDDEN:
            self._hidden_depth += 1
        if tag == "script":
            self._script_type = attributes.get("type", "").casefold()
            self._script_data = []
            return
        if self._script_type is not None:
            return
        if tag in self._CONTAINERS:
            self._containers.append(_Capture(tag=tag, text=[], links=[]))
        if tag == "a":
            href = attributes.get("href", "")
            self._anchor = _Capture(tag="a", text=[], links=[href] if href else [])
            if href:
                for container in self._containers:
                    container.links.append(href)
        elif tag in {"h1", "h2"}:
            self._heading = _Capture(tag=tag, text=[], links=[])
        elif tag == "tr":
            self._row = []
        elif tag in {"th", "td"} and self._row is not None:
            self._cell = []
        elif tag == "dt":
            self._term = []
        elif tag == "dd":
            self._definition = []
        elif tag == "meta":
            name = attributes.get("property") or attributes.get("name")
            content = attributes.get("content", "")
            if name and content:
                self.metadata.append((name, content))
        elif tag == "img":
            src = attributes.get("src") or attributes.get("data-src")
            if src:
                self.images.append((src, attributes.get("alt", "")))
        elif tag == "link":
            href = attributes.get("href", "")
            link_type = attributes.get("type", "").casefold()
            if href and (href.casefold().endswith(".pdf") or link_type == "application/pdf"):
                self.document_links.append((href, attributes.get("title", "")))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.casefold() not in {"meta", "img", "link", "br", "hr", "input"}:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._script_type is not None:
            self._script_data.append(data)
            return
        if self._hidden_depth:
            return
        cleaned = _clean_text(data)
        if not cleaned:
            return
        for container in self._containers:
            container.text.append(cleaned)
        if self._anchor is not None:
            self._anchor.text.append(cleaned)
        if self._heading is not None:
            self._heading.text.append(cleaned)
        if self._cell is not None:
            self._cell.append(cleaned)
        if self._term is not None:
            self._term.append(cleaned)
        if self._definition is not None:
            self._definition.append(cleaned)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if tag == "script" and self._script_type is not None:
            self.scripts.append((self._script_type, "".join(self._script_data).strip()))
            self._script_type = None
            self._script_data = []
            return
        if self._script_type is not None:
            return
        if tag == "a" and self._anchor is not None:
            href = self._anchor.links[0] if self._anchor.links else ""
            text = _clean_text(" ".join(self._anchor.text))
            if href:
                self.anchors.append((href, text))
                if href.casefold().split("?", 1)[0].endswith(".pdf"):
                    self.document_links.append((href, text))
            self._anchor = None
        elif tag in {"h1", "h2"} and self._heading is not None:
            text = _clean_text(" ".join(self._heading.text))
            if text:
                self.headings.append(text)
            self._heading = None
        elif tag in {"th", "td"} and self._cell is not None:
            if self._row is not None:
                self._row.append(_clean_text(" ".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            cells = [cell for cell in self._row if cell]
            if len(cells) >= 2:
                self.pairs.append((cells[0], " | ".join(cells[1:])))
            self._row = None
        elif tag == "dt" and self._term is not None:
            self._last_term = _clean_text(" ".join(self._term))
            self._term = None
        elif tag == "dd" and self._definition is not None:
            definition = _clean_text(" ".join(self._definition))
            if self._last_term and definition:
                self.pairs.append((self._last_term, definition))
            self._definition = None
        if tag in self._CONTAINERS:
            for index in range(len(self._containers) - 1, -1, -1):
                if self._containers[index].tag == tag:
                    capture = self._containers.pop(index)
                    text = _clean_text(" ".join(capture.text))
                    if text:
                        self.blocks.append((text, tuple(dict.fromkeys(capture.links))))
                    break
        if tag in self._HIDDEN and self._hidden_depth:
            self._hidden_depth -= 1

    def page(self) -> _SemanticPage:
        return _SemanticPage(
            scripts=tuple(self.scripts),
            pairs=tuple(dict.fromkeys(self.pairs)),
            blocks=tuple(dict.fromkeys(self.blocks)),
            anchors=tuple(dict.fromkeys(self.anchors)),
            headings=tuple(dict.fromkeys(self.headings)),
            metadata=tuple(dict.fromkeys(self.metadata)),
            images=tuple(dict.fromkeys(self.images)),
            document_links=tuple(dict.fromkeys(self.document_links)),
        )


@dataclass(frozen=True, slots=True)
class _StructuredRecord:
    sku: str
    url: str
    title: str
    data: dict[str, Any]
    method: str
    conflict_fields: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class _CatalogVariant:
    sku: str
    url: str
    title: str
    document: SourceDocument
    excerpt: str


def _json_values(script: str) -> Iterable[Any]:
    decoder = json.JSONDecoder()
    stripped = script.strip()
    try:
        yield json.loads(stripped)
        return
    except (json.JSONDecodeError, TypeError):
        pass
    attempts = 0
    cursor = 0
    while cursor < len(script) and attempts < 100:
        next_object = min(
            (position for position in (script.find("{", cursor), script.find("[", cursor)) if position >= 0),
            default=-1,
        )
        if next_object < 0:
            return
        attempts += 1
        try:
            value, end = decoder.raw_decode(script, next_object)
        except json.JSONDecodeError:
            cursor = next_object + 1
            continue
        yield value
        cursor = end


def _structured_records(page: _SemanticPage) -> tuple[_StructuredRecord, ...]:
    records: list[_StructuredRecord] = []

    def walk(
        node: Any,
        *,
        inherited_url: str = "",
        inherited_title: str = "",
        method: str,
    ) -> None:
        if isinstance(node, list):
            for item in node:
                walk(
                    item,
                    inherited_url=inherited_url,
                    inherited_title=inherited_title,
                    method=method,
                )
            return
        if not isinstance(node, dict):
            return
        current_url = str(node.get("url") or node.get("@id") or inherited_url or "")
        handle = node.get("handle")
        if (
            not current_url
            and isinstance(handle, str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*", handle)
        ):
            current_url = f"/products/{handle}"
        current_title = str(node.get("name") or node.get("title") or inherited_title or "")
        sku = node.get("sku")
        if isinstance(sku, (str, int)) and str(sku).strip():
            variant_id = node.get("id")
            record_url = current_url
            if (
                record_url
                and isinstance(variant_id, int)
                and variant_id > 0
                and "/products/" in urlsplit(record_url).path.casefold()
            ):
                record_url = _url_with_variant(record_url, variant_id)
            records.append(
                _StructuredRecord(
                    sku=str(sku).strip(),
                    url=record_url,
                    title=current_title,
                    data=node,
                    method=method,
                )
            )
        for child in node.values():
            if isinstance(child, (dict, list)):
                walk(
                    child,
                    inherited_url=current_url,
                    inherited_title=current_title,
                    method=method,
                )

    for script_type, script in page.scripts:
        method = "json_ld" if "ld+json" in script_type else "embedded_product_json"
        if method != "json_ld" and not any(
            marker in script.casefold() for marker in ('"sku"', '"variants"', '"product"')
        ):
            continue
        for value in _json_values(script):
            walk(value, method=method)

    deduplicated: dict[tuple[str, str, str], _StructuredRecord] = {}
    for record in records:
        key = (normalize_part_number(record.sku), record.url, record.method)
        existing = deduplicated.get(key)
        if existing is None:
            deduplicated[key] = record
            continue
        # Shopify themes serialize complementary views of the same variant
        # (analytics, JSON-LD, variantsJSON). Merge non-empty properties so
        # weight/options do not displace brand/description or vice versa.
        conflict_fields = set(existing.conflict_fields) | set(record.conflict_fields)

        def normalized_claims(item: _StructuredRecord) -> dict[str, str]:
            brand = item.data.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            claims: dict[str, Any] = {
                "Brand Name": brand,
                "Model #": item.data.get("model") or item.data.get("mpn"),
                "Weight": _shopify_variant_weight_pounds(item.data),
            }
            pack_claims = _structured_pack_claims(item.data)
            if pack_claims:
                claims["Box Qty"] = pack_claims
            variant_text = " ".join(
                _clean_text(str(value))
                for value in (
                    item.data.get("option3"),
                    item.data.get("title"),
                    item.title,
                )
                if value
            )
            claims["Length"] = _extract_overall_length_inches(variant_text)
            return {
                field: _clean_text(str(value)).casefold()
                for field, value in claims.items()
                if value is not None and _clean_text(str(value))
            }

        existing_claims = normalized_claims(existing)
        new_claims = normalized_claims(record)
        conflict_fields.update(
            field
            for field in existing_claims.keys() & new_claims.keys()
            if existing_claims[field] != new_claims[field]
        )
        merged = dict(existing.data)
        if any(existing.data.get(k) and record.data.get(k)
               and _clean_text(str(existing.data[k])).casefold() != _clean_text(str(record.data[k])).casefold()
               for k in ('option1', 'option2', 'option3')):
            conflict_fields.add('Specification')
        merged.update(
            {
                name: value
                for name, value in record.data.items()
                if value not in (None, "", [], {})
            }
        )
        deduplicated[key] = _StructuredRecord(
            sku=existing.sku,
            url=existing.url,
            title=max((existing.title, record.title), key=len),
            data=merged,
            method=existing.method,
            conflict_fields=frozenset(conflict_fields),
        )
    return tuple(deduplicated.values())


def _page_from_document(document: SourceDocument) -> _SemanticPage:
    parser = _SemanticHTMLParser()
    parser.feed(document.body.decode("utf-8", errors="replace"))
    parser.close()
    return parser.page()


def _label_key(value: str) -> str:
    return _clean_text(value).casefold().rstrip(":")


def _measurement_is_packaging(label: str) -> bool:
    normalized = _label_key(label)
    return any(word in normalized for word in _PACKAGE_WORDS)


def _semantic_pairs(page: _SemanticPage) -> tuple[tuple[str, str], ...]:
    """Combine explicit tables/lists with visible `label: value` text blocks."""

    pairs = list(page.pairs)
    for text, _links in page.blocks:
        if not 3 <= len(text) <= 1_200 or ":" not in text:
            continue
        label, value = (_clean_text(part) for part in text.split(":", 1))
        if (
            not label
            or not value
            or len(label) > 120
            or len(value) > 1_000
            or re.fullmatch(r"[\w #./&()'’-]+", label, flags=re.UNICODE) is None
        ):
            continue
        pairs.append((label, value))
    return tuple(dict.fromkeys(pairs))


class MerrillAdapter:
    """Evidence-first adapter for public Merrill product pages.

    It intentionally relies on product semantics (SKU, JSON-LD, label/value
    structures, and official links), never on generated CSS class names.
    """

    def __init__(
        self,
        *,
        http: SafeHttpClient,
        base_url: str = "https://merrillmfg.com",
        rendered_fetcher: RenderedPageFetcher | None = None,
        archive: SourceArchive | None = None,
        catalog_page_limit: int = 10,
    ) -> None:
        if catalog_page_limit < 1 or catalog_page_limit > 20:
            raise ValueError("catalog_page_limit must be between 1 and 20")
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.rendered_fetcher = rendered_fetcher
        self.archive = archive
        self.catalog_page_limit = catalog_page_limit
        self._catalog_variants: dict[str, tuple[_CatalogVariant, ...]] | None = None
        self.discovery_evidence: list[dict[str, str]] = []

    def discover(self, part_number: str) -> DiscoveryResult:
        if not normalize_part_number(part_number):
            raise ValueError("Part # cannot be blank")
        search_url = f"{self.base_url}/search?q={quote_plus(part_number)}&type=product"
        document = self.http.get(search_url, expected_mime_types=("text/html", "application/xhtml+xml"))
        self._archive(document)
        result = self._discover_in_document(part_number, document, allow_document_url=False)
        if result.status is not DiscoveryStatus.NO_SOURCE:
            return result
        if self.rendered_fetcher is not None:
            rendered = self.rendered_fetcher.fetch(search_url)
            self.http.validate_external_document(
                rendered,
                expected_mime_types=("text/html", "application/xhtml+xml"),
            )
            self._archive(rendered)
            rendered_result = self._discover_in_document(
                part_number,
                rendered,
                allow_document_url=False,
            )
            if rendered_result.status is not DiscoveryStatus.NO_SOURCE:
                return rendered_result
        return self._discover_in_catalog(part_number)

    def _discover_in_catalog(self, part_number: str) -> DiscoveryResult:
        variants = self._load_catalog().get(normalize_part_number(part_number), ())
        candidates = tuple(
            ProductCandidate(
                requested_part_number=part_number,
                observed_part_number=variant.sku,
                url=variant.url,
                title=variant.title,
                rank=99,
                provenance=self._provenance(
                    variant.document,
                    variant.excerpt,
                    "shopify_catalog_variant",
                ),
            )
            for variant in variants
        )
        exact_urls = {_canonical_url(item.url) for item in candidates if item.exact}
        if _one_product_identity(candidates):
            return DiscoveryResult(
                status=DiscoveryStatus.EXACT,
                requested_part_number=part_number,
                candidates=candidates,
                reason="One exact Part # variant was confirmed in the official catalog",
            )
        if exact_urls:
            return DiscoveryResult(
                status=DiscoveryStatus.AMBIGUOUS,
                requested_part_number=part_number,
                candidates=candidates,
                reason="Exact Part # appears on multiple official catalog URLs",
            )
        return DiscoveryResult(
            status=DiscoveryStatus.NO_SOURCE,
            requested_part_number=part_number,
            candidates=candidates,
            reason="No exact Part # product URL was confirmed",
        )

    def _load_catalog(self) -> dict[str, tuple[_CatalogVariant, ...]]:
        if self._catalog_variants is not None:
            return self._catalog_variants

        collected: dict[str, list[_CatalogVariant]] = {}
        page_size = 250
        for page_number in range(1, self.catalog_page_limit + 1):
            catalog_url = (
                f"{self.base_url}/products.json?limit={page_size}&page={page_number}"
            )
            document = self.http.get(
                catalog_url,
                expected_mime_types=("application/json", "application/vnd.api+json"),
            )
            self._archive(document)
            try:
                payload = json.loads(document.body)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError("Official catalog is unreadable; absence is unproven") from exc
            products = payload.get("products") if isinstance(payload, dict) else None
            if not isinstance(products, list):
                raise ValueError("Official catalog schema is invalid; absence is unproven")
            for product in products:
                if not isinstance(product, dict):
                    raise ValueError("Malformed official product; absence is unproven")
                handle = product.get("handle")
                if not isinstance(handle, str) or re.fullmatch(
                    r"[a-z0-9][a-z0-9-]*",
                    handle,
                ) is None:
                    raise ValueError("Official product has no valid handle; absence is unproven")
                title = _clean_text(str(product.get("title") or ""))
                variants = product.get("variants")
                if not isinstance(variants, list):
                    raise ValueError("Official variants are unreadable; absence is unproven")
                for variant in variants:
                    if not isinstance(variant, dict):
                        raise ValueError("Malformed official variant; absence is unproven")
                    sku = variant.get("sku")
                    variant_id = variant.get("id")
                    if not isinstance(sku, str) or not sku.strip():
                        continue
                    if not isinstance(variant_id, int) or variant_id < 1:
                        raise ValueError("Official SKU has no valid variant ID; absence is unproven")
                    url = _canonical_url(
                        f"{self.base_url}/products/{handle}?variant={variant_id}"
                    )
                    if not self.http.url_allowed_by_policy(url):
                        continue
                    excerpt = json.dumps(
                        {
                            "handle": handle,
                            "sku": sku.strip(),
                            "title": title,
                            "variantId": variant_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    collected.setdefault(normalize_part_number(sku), []).append(
                        _CatalogVariant(
                            sku=sku.strip(),
                            url=url,
                            title=title,
                            document=document,
                            excerpt=excerpt,
                        )
                    )
            if len(products) < page_size:
                break
        else:
            raise ValueError("Official catalog pagination limit reached; absence is unproven")

        self._catalog_variants = {
            sku: tuple(
                {
                    (_canonical_url(item.url), normalize_part_number(item.sku)): item
                    for item in variants
                }.values()
            )
            for sku, variants in collected.items()
        }
        return self._catalog_variants

    def extract(self, candidate: ProductCandidate) -> ExtractionResult:
        if not candidate.exact:
            return ExtractionResult(
                status=ExtractionStatus.NO_SOURCE,
                requested_part_number=candidate.requested_part_number,
                product_url=None,
                identity=None,
                evidence=(),
                assets=(),
                reason="Candidate Part # is not an exact normalized match",
            )
        document = self.http.get(
            candidate.url,
            expected_mime_types=("text/html", "application/xhtml+xml"),
        )
        self._archive(document)
        result = self.extract_document(document, candidate.requested_part_number)
        if result.status is ExtractionStatus.NO_SOURCE and self.rendered_fetcher is not None:
            rendered = self.rendered_fetcher.fetch(candidate.url)
            self.http.validate_external_document(
                rendered,
                expected_mime_types=("text/html", "application/xhtml+xml"),
            )
            self._archive(rendered)
            result = self.extract_document(rendered, candidate.requested_part_number)
        return result

    def extract_document(self, document: SourceDocument, part: str) -> ExtractionResult:
        """Parse retained bytes using the legacy rules, without acquiring or archiving.

        URL policy is still consulted for identities and assets. The caller may
        supply an offline policy; rendering remains solely in ``extract``.
        """
        identity_result = self._discover_in_document(part, document, allow_document_url=True)
        if identity_result.status is DiscoveryStatus.AMBIGUOUS:
            return ExtractionResult(
                status=ExtractionStatus.AMBIGUOUS,
                requested_part_number=part,
                product_url=document.final_url,
                identity=None,
                evidence=(),
                assets=(),
                reason="Product page contains multiple exact identity candidates",
            )
        if identity_result.status is DiscoveryStatus.NO_SOURCE:
            return ExtractionResult(
                status=ExtractionStatus.NO_SOURCE,
                requested_part_number=part,
                product_url=document.final_url,
                identity=None,
                evidence=(),
                assets=(),
                reason="Exact Part # was not confirmed on the product page",
            )

        identity = max(
            (item for item in identity_result.candidates if item.exact),
            key=lambda item: (_variant_id(item.url) is not None, item.rank, item.url),
        )
        page = _page_from_document(document)
        evidence = self._extract_evidence(part, document, page, identity)
        from product_mvp.fields.accessories.resolver import extract_evidence as extract_accessories
        accessories = extract_accessories(document, part)
        if accessories.value['records'] or any(
                issue != 'NO_COMPLETE_EXACT_RELATION_TABLE' for issue in accessories.value['issues']):
            evidence.append(accessories)
        assets = self._extract_assets(document, page, part)
        requires_review = any(item.review_required for item in (*evidence, *assets))
        return ExtractionResult(
            status=ExtractionStatus.REVIEW if requires_review else ExtractionStatus.EXACT,
            requested_part_number=part,
            product_url=document.final_url,
            identity=identity,
            evidence=tuple(evidence),
            assets=tuple(assets),
            reason=(
                "At least one field or asset requires operator review"
                if requires_review
                else "Exact product evidence extracted"
            ),
            source_document=document,
        )

    def _discover_in_document(
        self,
        part_number: str,
        document: SourceDocument,
        *,
        allow_document_url: bool,
    ) -> DiscoveryResult:
        page = _page_from_document(document)
        candidates: list[ProductCandidate] = []

        for record in _structured_records(page):
            raw_url = record.url or (document.final_url if allow_document_url else "")
            resolved_url = urljoin(document.final_url, raw_url) if raw_url else ""
            if not resolved_url or not self.http.url_allowed_by_policy(resolved_url):
                continue
            candidates.append(
                self._candidate(
                    part_number=part_number,
                    observed=record.sku,
                    url=resolved_url,
                    title=record.title,
                    rank=100 if record.method == "json_ld" else 98,
                    document=document,
                    excerpt=json.dumps(record.data, ensure_ascii=False, sort_keys=True),
                    method=record.method,
                )
            )

        for label, value in _semantic_pairs(page):
            if _label_key(label) not in _PART_LABELS:
                continue
            containing_blocks = [
                (text, links)
                for text, links in page.blocks
                if value in text and len(
                    {
                        urljoin(document.final_url, link)
                        for link in links
                        if self._product_link_allowed(document.final_url, link)
                    }
                )
                == 1
            ]
            urls = {
                next(
                    urljoin(document.final_url, link)
                    for link in links
                    if self._product_link_allowed(document.final_url, link)
                )
                for _, links in containing_blocks
            }
            if allow_document_url and not urls:
                urls = {document.final_url}
            for url in urls:
                candidates.append(
                    self._candidate(
                        part_number=part_number,
                        observed=value,
                        url=url,
                        title=next((text for text, _ in containing_blocks), ""),
                        rank=92,
                        document=document,
                        excerpt=f"{label}: {value}",
                        method="semantic_label_value",
                    )
                )

        for href, anchor_text in page.anchors:
            if not _contains_exact_part(anchor_text, part_number):
                continue
            if not self._product_link_allowed(document.final_url, href):
                continue
            candidates.append(
                self._candidate(
                    part_number=part_number,
                    observed=part_number,
                    url=urljoin(document.final_url, href),
                    title=anchor_text,
                    rank=75,
                    document=document,
                    excerpt=anchor_text,
                    method="semantic_product_link",
                )
            )

        deduplicated: dict[tuple[str, str], ProductCandidate] = {}
        for item in sorted(candidates, key=lambda candidate: candidate.rank, reverse=True):
            key = (_canonical_url(item.url), normalize_part_number(item.observed_part_number))
            deduplicated.setdefault(key, item)
        ranked = tuple(
            sorted(
                deduplicated.values(),
                key=lambda item: (item.exact, item.rank, item.url),
                reverse=True,
            )
        )
        exact_urls = {_canonical_url(item.url) for item in ranked if item.exact}
        if _one_product_identity(ranked):
            return DiscoveryResult(
                status=DiscoveryStatus.EXACT,
                requested_part_number=part_number,
                candidates=ranked,
                reason="One exact Part # product URL was confirmed",
            )
        if exact_urls:
            return DiscoveryResult(
                status=DiscoveryStatus.AMBIGUOUS,
                requested_part_number=part_number,
                candidates=ranked,
                reason="Exact Part # appears on multiple product URLs",
            )
        return DiscoveryResult(
            status=DiscoveryStatus.NO_SOURCE,
            requested_part_number=part_number,
            candidates=ranked,
            reason="No exact Part # product URL was confirmed",
        )

    def _candidate(
        self,
        *,
        part_number: str,
        observed: str,
        url: str,
        title: str,
        rank: int,
        document: SourceDocument,
        excerpt: str,
        method: str,
    ) -> ProductCandidate:
        return ProductCandidate(
            requested_part_number=part_number,
            observed_part_number=observed,
            url=_canonical_url(url),
            title=_clean_text(title),
            rank=rank,
            provenance=self._provenance(document, excerpt, method),
        )

    def _product_link_allowed(self, base_url: str, raw_url: str) -> bool:
        resolved = urljoin(base_url, raw_url)
        if not self.http.url_allowed_by_policy(resolved):
            return False
        return "/products/" in urlsplit(resolved).path.casefold()

    def _extract_evidence(
        self,
        part_number: str,
        document: SourceDocument,
        page: _SemanticPage,
        identity: ProductCandidate,
    ) -> list[FieldEvidence]:
        output: list[FieldEvidence] = [
            FieldEvidence(
                field="Part #",
                value=part_number,
                source_label="Part #",
                provenance=identity.provenance,
                claim_status=ClaimStatus.SUPPORTED_CURRENT,
                claim_scope=ClaimScope.EXACT_VARIANT,
            )
        ]
        seen_automatic_fields = {"Part #"}

        exact_records = [
            record
            for record in _structured_records(page)
            if normalize_part_number(record.sku) == normalize_part_number(part_number)
        ]
        from product_mvp.adapters.merrill_scoped import full_descriptions, variant_pairs
        exact_conflicts = _exact_structured_conflict_fields(exact_records)
        option_values = {}
        for record in exact_records:
            for parameter, value, key in variant_pairs(record.data):
                option_values.setdefault(parameter, {}).setdefault(value, (record, key))
        for parameter, values in option_values.items():
            for value, (record, key) in values.items():
                conflict = len(values) > 1
                output.append(FieldEvidence(field="Specification", value={"parameter": parameter, "value": value},
                    source_label=parameter, provenance=self._provenance(document,
                        json.dumps({"sku": record.sku, key: record.data[key]}, ensure_ascii=False), "exact_variant_option:" + key),
                    claim_status=ClaimStatus.CONFLICT if conflict else ClaimStatus.SUPPORTED_CURRENT,
                    claim_scope=ClaimScope.EXACT_VARIANT, review_required=conflict,
                    review_reason=_EXACT_SOURCE_CONFLICT if conflict else None))
        descriptions = full_descriptions(document.body.decode('utf-8', errors='replace'))
        if descriptions:
            for description in descriptions:
                self._add_simple_evidence(output, set(), field="Description", value=description,
                    label="full product description", document=document, method="scoped_product_description",
                    review=True, review_reason=_UNSCOPED_PAGE_TEXT_REVIEW,
                    claim_scope=ClaimScope.FAMILY_SERIES,
                    status_override=ClaimStatus.CONFLICT if len(descriptions) > 1 else ClaimStatus.MISSING)
            seen_automatic_fields.add("Description")
        page_skus = {
            normalize_part_number(record.sku)
            for record in _structured_records(page)
            if normalize_part_number(record.sku)
        }
        mixed_variant_page = len(page_skus) > 1
        for record in exact_records:
            # Only a SKU-owned structured property is an exact commercial
            # packaging candidate. Inherited product/family titles and loose
            # page labels remain review evidence, never an automatic count.
            for key in ("name", "title"):
                statement = record.data.get(key)
                if not isinstance(statement, str) or not COMMERCIAL.search(statement):
                    continue
                output.append(FieldEvidence(
                    field="Box Qty", value=statement,
                    source_label=f"exact SKU {key}",
                    provenance=self._provenance(
                        document,
                        json.dumps({"sku": record.sku, key: statement}, ensure_ascii=False),
                        f"{record.method}:exact_commercial_packaging:{key}",
                    ),
                    claim_status=ClaimStatus.SUPPORTED_CURRENT,
                    claim_scope=ClaimScope.EXACT_VARIANT,
                    review_required=False,
                ))
            brand = record.data.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Brand Name",
                value=brand,
                label="brand",
                document=document,
                method=record.method,
            )
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Name",
                value=record.title,
                label="name",
                document=document,
                method=record.method,
                review=True,
                review_reason=_TEXT_CLAIM_REVIEW,
            )
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Description",
                value=record.data.get("description"),
                label="description",
                document=document,
                method=record.method,
                review=True,
                review_reason=_TEXT_CLAIM_REVIEW,
            )
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Model #",
                value=record.data.get("model") or record.data.get("mpn"),
                label="model",
                document=document,
                method=record.method,
            )
            if "Model #" not in seen_automatic_fields:
                model_match = _MODEL_TOKEN_RE.search(record.title)
                if model_match is not None:
                    self._add_simple_evidence(
                        output,
                        seen_automatic_fields,
                        field="Model #",
                        value=model_match.group(0),
                        label="product title model",
                        document=document,
                        method=f"{record.method}:model_token",
                    )

            if "Weight" not in seen_automatic_fields:
                variant_weight = _shopify_variant_weight_pounds(record.data)
                if variant_weight is not None:
                    output.append(
                        FieldEvidence(
                            field="Weight",
                            value=variant_weight,
                            source_label="Shopify variant weight",
                            provenance=self._provenance(
                                document,
                                json.dumps(
                                    {
                                        "sku": record.sku,
                                        "weight": record.data.get("weight"),
                                        "grams": record.data.get("grams"),
                                        "weight_unit": record.data.get("weight_unit"),
                                    },
                                    ensure_ascii=False,
                                    sort_keys=True,
                                ),
                                f"{record.method}:shopify_variant_weight_grams_to_lb",
                            ),
                            claim_status=ClaimStatus.SUPPORTED_CURRENT,
                            claim_scope=ClaimScope.EXACT_VARIANT,
                            review_required=False,
                            review_reason=None,
                        )
                    )
                    seen_automatic_fields.add("Weight")

            if "Length" not in seen_automatic_fields:
                variant_text = " ".join(
                    _clean_text(str(value))
                    for value in (
                        record.data.get("option3"),
                        record.data.get("title"),
                        record.title,
                    )
                    if value
                )
                overall_length = _extract_overall_length_inches(variant_text)
                if overall_length is not None:
                    output.append(
                        FieldEvidence(
                            field="Length",
                            value=overall_length,
                            source_label="Overall length",
                            provenance=self._provenance(
                                document,
                                variant_text,
                                f"{record.method}:explicit_overall_length",
                            ),
                            claim_status=ClaimStatus.MISSING,
                            claim_scope=ClaimScope.EXACT_VARIANT,
                            review_required=True,
                            review_reason="THREE_PRODUCT_DIMENSIONS_REQUIRED",
                        )
                    )
                    seen_automatic_fields.add("Length")

        if exact_conflicts:
            output = [
                replace(
                    item,
                    claim_status=ClaimStatus.CONFLICT,
                    review_required=True,
                    review_reason=_EXACT_SOURCE_CONFLICT,
                )
                if item.field in exact_conflicts
                and item.claim_scope is ClaimScope.EXACT_VARIANT
                else item
                for item in output
            ]

        if "Name" not in seen_automatic_fields and page.headings:
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Name",
                value=page.headings[0],
                label="h1",
                document=document,
                method="semantic_heading",
                review=True,
                review_reason=_UNSCOPED_PAGE_TEXT_REVIEW,
                claim_scope=ClaimScope.FAMILY_SERIES,
            )
        if "Description" not in seen_automatic_fields:
            description = next(
                (value for name, value in page.metadata if name.casefold() in {"description", "og:description"}),
                None,
            )
            self._add_simple_evidence(
                output,
                seen_automatic_fields,
                field="Description",
                value=description,
                label="meta description",
                document=document,
                method="semantic_metadata",
                review=True,
                review_reason=_UNSCOPED_PAGE_TEXT_REVIEW,
                claim_scope=ClaimScope.FAMILY_SERIES,
            )

        # Free-form `label: value` blocks may contain useful manufacturer
        # attributes, but they are never automatic evidence. Noise is rejected
        # below and every surviving unscoped claim remains REVIEW/CONFLICT.
        for label, raw_value in _semantic_pairs(page):
            key = _label_key(label)
            if ((key == "material" and "Riser pipe" in option_values)
                    or (key == "bury depth" and "Bury depth" in option_values)
                    or (key == "hydrant type" and "Hydrant type" in option_values)):
                # UI selectors list all available variants, not competing source facts.
                continue
            if key in _PART_LABELS:
                continue
            if _contains_ui_or_commerce_noise(label, raw_value):
                continue
            unscoped_reason = (
                _MIXED_VARIANT_REVIEW
                if mixed_variant_page
                else _UNSCOPED_PAGE_PAIR_REVIEW
            )
            unscoped_status = (
                ClaimStatus.CONFLICT
                if mixed_variant_page
                else ClaimStatus.MISSING
            )
            if key in {"brand", "manufacturer"}:
                self._add_simple_evidence(
                    output,
                    seen_automatic_fields,
                    field="Brand Name",
                    value=raw_value,
                    label=label,
                    document=document,
                    method="semantic_label_value",
                    review=True,
                    review_reason=unscoped_reason,
                    claim_scope=ClaimScope.FAMILY_SERIES,
                    status_override=unscoped_status,
                )
                continue
            if key in {"model", "model #", "model number", "mpn"}:
                self._add_simple_evidence(
                    output,
                    seen_automatic_fields,
                    field="Model #",
                    value=raw_value,
                    label=label,
                    document=document,
                    method="semantic_label_value",
                    review=True,
                    review_reason=unscoped_reason,
                    claim_scope=ClaimScope.FAMILY_SERIES,
                    status_override=unscoped_status,
                )
                continue
            if "weight" in key:
                pounds = extract_weight_pounds(raw_value)
                if pounds is not None:
                    packaging = _measurement_is_packaging(label)
                    output.append(
                        FieldEvidence(
                            field="Weight",
                            value=pounds,
                            source_label=label,
                            provenance=self._provenance(
                                document,
                                f"{label}: {raw_value}",
                                "semantic_measurement",
                            ),
                            claim_status=(
                                ClaimStatus.CONFLICT
                                if packaging or mixed_variant_page
                                else ClaimStatus.MISSING
                            ),
                            claim_scope=ClaimScope.FAMILY_SERIES,
                            review_required=True,
                            review_reason=(
                                "PACKAGE_OR_SHIPPING_MEASUREMENT"
                                if packaging
                                else unscoped_reason
                            ),
                        )
                    )
                continue
            if "dimension" in key or key in {"size", "overall size", "overall dimensions"}:
                dimensions = extract_dimensions(raw_value)
                if dimensions is not None:
                    packaging = _measurement_is_packaging(label)
                    for field, measurement in zip(
                        ("Length", "Width", "Height"), dimensions, strict=True
                    ):
                        output.append(
                            FieldEvidence(
                                field=field,
                                value=measurement,
                                source_label=label,
                                provenance=self._provenance(
                                    document,
                                    f"{label}: {raw_value}",
                                    "semantic_measurement_sorted_descending",
                                ),
                                claim_status=(
                                    ClaimStatus.CONFLICT
                                    if packaging or mixed_variant_page
                                    else ClaimStatus.MISSING
                                ),
                                claim_scope=ClaimScope.FAMILY_SERIES,
                                review_required=True,
                                review_reason=(
                                    "PACKAGE_OR_SHIPPING_MEASUREMENT"
                                    if packaging
                                    else unscoped_reason
                                ),
                            )
                        )
                continue
            if key in {"unit of measure", "uom", "sold as"}:
                self._add_simple_evidence(
                    output,
                    seen_automatic_fields,
                    field="Unit of Measure",
                    value=raw_value,
                    label=label,
                    document=document,
                    method="semantic_label_value",
                    review=True,
                    review_reason=unscoped_reason,
                    claim_scope=ClaimScope.FAMILY_SERIES,
                    status_override=unscoped_status,
                )
                continue
            if key in {"box qty", "box quantity"}:
                quantity_match = re.search(r"\b\d+\b", raw_value)
                if quantity_match:
                    self._add_simple_evidence(
                        output,
                        seen_automatic_fields,
                        field="Box Qty",
                        value=int(quantity_match.group()),
                        label=label,
                        document=document,
                        method="semantic_label_value",
                        review=True,
                        review_reason=unscoped_reason,
                        claim_scope=ClaimScope.FAMILY_SERIES,
                        status_override=unscoped_status,
                    )
                continue
            # A shipping/master case count is not the commercial sales
            # multiplier. Retain its raw label for review, never rename it
            # Box Qty at extraction time.
            if key in {"case qty", "case quantity"}:
                output.append(
                    FieldEvidence(
                        field="Specification",
                        value={"parameter": label, "value": raw_value},
                        source_label=label,
                        provenance=self._provenance(
                            document, f"{label}: {raw_value}", "semantic_specification_pair"
                        ),
                        claim_status=unscoped_status,
                        claim_scope=ClaimScope.FAMILY_SERIES,
                        review_required=True,
                        review_reason=unscoped_reason,
                    )
                )
                continue
            if raw_value and len(label) <= 120 and len(raw_value) <= 1000:
                output.append(
                    FieldEvidence(
                        field="Specification",
                        value={"parameter": label, "value": raw_value},
                        source_label=label,
                        provenance=self._provenance(
                            document,
                            f"{label}: {raw_value}",
                            "semantic_specification_pair",
                        ),
                        claim_status=unscoped_status,
                        claim_scope=ClaimScope.FAMILY_SERIES,
                        review_required=True,
                        review_reason=unscoped_reason,
                    )
                )
        return output

    def _add_simple_evidence(
        self,
        output: list[FieldEvidence],
        seen: set[str],
        *,
        field: str,
        value: Any,
        label: str,
        document: SourceDocument,
        method: str,
        review: bool = False,
        review_reason: str | None = None,
        claim_scope: ClaimScope = ClaimScope.EXACT_VARIANT,
        status_override: ClaimStatus | None = None,
    ) -> None:
        if field in seen or value is None:
            return
        if isinstance(value, str):
            value = _clean_text(value)
            if not value:
                return
        claim_status = status_override or (
            ClaimStatus.MISSING if review else ClaimStatus.SUPPORTED_CURRENT
        )
        if field == "Description" and isinstance(value, str) and _looks_truncated_text(value):
            review = True
            review_reason = _TRUNCATED_TEXT_REVIEW
            claim_status = ClaimStatus.CONFLICT
        output.append(
            FieldEvidence(
                field=field,
                value=value,
                source_label=label,
                provenance=self._provenance(document, f"{label}: {value}", method),
                claim_status=claim_status,
                claim_scope=claim_scope,
                review_required=review,
                review_reason=review_reason,
            )
        )
        seen.add(field)

    def _extract_assets(
        self,
        document: SourceDocument,
        page: _SemanticPage,
        part_number: str,
    ) -> list[AssetCandidate]:
        assets: list[AssetCandidate] = []
        seen_urls: set[str] = set()
        exact_records = [
            record
            for record in _structured_records(page)
            if normalize_part_number(record.sku) == normalize_part_number(part_number)
        ]
        structured_images: list[str] = []
        for record in exact_records:
            raw_images = record.data.get("image") or record.data.get("images") or []
            if isinstance(raw_images, (str, dict)):
                raw_images = [raw_images]
            if isinstance(raw_images, list):
                for raw_image in raw_images:
                    if isinstance(raw_image, dict):
                        raw_image = raw_image.get("url") or raw_image.get("contentUrl")
                    if isinstance(raw_image, str):
                        structured_images.append(raw_image)

        for raw_url in structured_images:
            self._append_asset(
                assets,
                seen_urls,
                kind=AssetKind.IMAGE,
                raw_url=raw_url,
                label="structured product image",
                document=document,
                method="structured_product_asset",
                review=True,
                review_reason="VARIANT_IMAGE_APPLICABILITY_UNVERIFIED",
            )
        for raw_url, alt in page.images:
            self._append_asset(
                assets,
                seen_urls,
                kind=AssetKind.IMAGE,
                raw_url=raw_url,
                label=alt or "page image",
                document=document,
                method="semantic_image",
                review=True,
                review_reason="UNSTRUCTURED_PAGE_IMAGE",
            )
        for raw_url, title in page.document_links:
            self._append_asset(
                assets,
                seen_urls,
                kind=AssetKind.DOCUMENT,
                raw_url=raw_url,
                label=title or "PDF document",
                document=document,
                method="semantic_pdf_link",
                review=True,
                review_reason="DOCUMENT_APPLICABILITY_UNVERIFIED",
            )
        return assets

    def _append_asset(
        self,
        assets: list[AssetCandidate],
        seen_urls: set[str],
        *,
        kind: AssetKind,
        raw_url: str,
        label: str,
        document: SourceDocument,
        method: str,
        review: bool,
        review_reason: str | None = None,
    ) -> None:
        url = _canonical_url(urljoin(document.final_url, unescape(raw_url)))
        dedupe_key = _asset_dedupe_key(url)
        if dedupe_key in seen_urls or not self.http.url_allowed_by_policy(url):
            return
        filename = unquote(PurePosixPath(urlsplit(url).path).name)
        if not filename:
            return
        suffix = PurePosixPath(filename.casefold()).suffix
        if kind is AssetKind.IMAGE and (
            suffix not in _RASTER_IMAGE_SUFFIXES
            or _looks_like_ui_asset(label, filename)
        ):
            return
        seen_urls.add(dedupe_key)
        assets.append(
            AssetCandidate(
                kind=kind,
                url=url,
                filename=filename,
                provenance=self._provenance(document, f"{label}: {url}", method),
                review_required=review,
                review_reason=review_reason,
            )
        )

    @staticmethod
    def _provenance(
        document: SourceDocument,
        excerpt: str,
        method: str,
    ) -> Provenance:
        return Provenance(
            url=document.final_url,
            excerpt=_excerpt(excerpt),
            method=f"{document.method}:{method}",
            captured_at=document.fetched_at,
            source_sha256=document.sha256,
        )

    def _archive(self, document: SourceDocument) -> None:
        if self.archive is not None:
            self.archive.archive(document)
        proof = {"url": document.final_url, "sha256": document.sha256,
                 "fetchedAt": document.fetched_at}
        if proof not in self.discovery_evidence:
            self.discovery_evidence.append(proof)
