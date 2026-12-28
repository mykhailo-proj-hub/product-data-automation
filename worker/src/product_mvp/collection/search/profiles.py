"""Explicit new passport profile recipe; no installation or access grant."""
from ..profiles import http_acquisition_profiles, validate_profiles
from .installation import snapshot


def http_search_profiles(*, official_domains, **kwargs):
    passports = snapshot(official_domains)
    profiles = http_acquisition_profiles(**kwargs)
    intervals = [entry['passport']['effectiveIntervalMilliseconds'] for entry in passports.values()]
    profiles['RESOURCE']['originStartIntervalMilliseconds'] = max([5050, *intervals])
    return validate_profiles(profiles)
