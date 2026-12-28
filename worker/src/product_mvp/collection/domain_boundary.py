"""Exact address and domain boundaries with an offline Public Suffix List."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from .http_transport import TransportError, validate_url


def split_address(url):
    """Separate only the anchor. Query order, encoding and signatures stay exact."""
    if not isinstance(url, str):
        raise TypeError('address must be a string')
    address, separator, anchor = url.partition('#')
    validate_url(address)
    return address, anchor if separator else None


def official_candidate(url, domains):
    """Domain membership is only a discovery filter, never source authority."""
    try:
        host = validate_url(split_address(url)[0]).host
    except (TransportError, TypeError, ValueError):
        return False
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


PSL_VERSION = '2026-12-02_10-00-59_UTC'
PSL_SHA256 = '37a3594101a4be044f222a47643b451ec6453cc511264fd58f145e1a9746657d'


@lru_cache(maxsize=1)
def _rules():
    raw = Path(__file__).with_name('public_suffix_list.dat').read_bytes()
    if sha256(raw).hexdigest() != PSL_SHA256:
        raise ValueError('Bundled Public Suffix List checksum mismatch')
    literal, wildcard, exceptions = set(), set(), set()
    for line in raw.decode('utf-8').splitlines():
        rule = line.strip()
        if not rule or rule.startswith('//'):
            continue
        if rule.startswith('!'):
            destinations, rule = exceptions, rule[1:]
        elif rule.startswith('*.'):
            destinations, rule = wildcard, rule[2:]
        else:
            destinations = literal
        destinations.add(rule.encode('idna').decode('ascii').lower())
    return literal, wildcard, exceptions


def _registered(host):
    literal, wildcard, exceptions = _rules()
    labels = host.split('.')
    length = len(labels)
    # Unknown suffixes are deliberately closed rather than treated as implicit '*'.
    suffix_labels = 0
    for offset in range(length):
        suffix = '.'.join(labels[offset:])
        depth = length - offset
        if suffix in exceptions:
            suffix_labels = depth - 1
            break
        if suffix in literal:
            suffix_labels = max(suffix_labels, depth)
        if offset and suffix in wildcard:
            suffix_labels = max(suffix_labels, depth + 1)
    if suffix_labels and suffix_labels < length:
        return '.'.join(labels[-(suffix_labels + 1):])
    return None


def common_registered_domain(first_url, second_url):
    """Return a proved registrable HTTPS domain; never an access decision."""
    try:
        first = _registered(validate_url(first_url).host)
        second = _registered(validate_url(second_url).host)
    except (OSError, TransportError, ValueError):
        return None
    return first if first and first == second else None


def permitted_sitemap_child(parent_origin, child_url):
    """Keep exact-origin routes and require a known PSL boundary for origin changes."""
    try:
        if validate_url(parent_origin).host == validate_url(child_url).host:
            return True
    except (TransportError, ValueError):
        return False
    return common_registered_domain(parent_origin, child_url) is not None
