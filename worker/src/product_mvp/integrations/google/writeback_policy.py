"""Explicit writeback profile selection; no credential, file-content or network IO."""
from dataclasses import dataclass
from pathlib import Path
import re

from product_mvp.integrations.google.auth import require_write_scopes, require_test_mvp_scopes

LEGACY = 'LEGACY'
TEST_MVP = 'TEST_MVP_CREATED_FILES_V1'
TEST_TOKEN_FILE = Path('/run/secrets/google-token-test-mvp/google_token.json')
_TEST_TOKEN_SUFFIX = ('secrets', 'google-token-test-mvp', 'google_token.json')


def validate_profile(profile):
    if profile not in (LEGACY, TEST_MVP):
        raise ValueError('WRITEBACK_PROFILE_INVALID')


def validate_test_targets(targets):
    if (not isinstance(targets, (tuple, list)) or not targets
            or any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value)
                for value in targets) or len(set(targets)) != len(targets)):
        raise ValueError('WRITEBACK_TEST_TARGETS_REQUIRED')
    return tuple(targets)


def require_profile_scopes(credentials, profile=LEGACY):
    validate_profile(profile)
    if profile == LEGACY:
        require_write_scopes(credentials)
    else:
        require_test_mvp_scopes(credentials)


@dataclass(frozen=True)
class WritebackPolicy:
    profile: str
    targets: tuple[str, ...]
    token_file: Path


def configured_policy(settings):
    profile = getattr(settings, 'writeback_profile', LEGACY)
    validate_profile(profile)
    if profile == LEGACY:
        return WritebackPolicy(profile, settings.writeback_allowed_targets,
            getattr(settings, 'google_token_file', Path('/run/secrets/google-token/google_token.json')))
    targets = validate_test_targets(getattr(settings, 'writeback_test_mvp_allowed_targets', ()))
    if set(targets) & set(settings.writeback_allowed_targets):
        raise ValueError('WRITEBACK_TEST_TARGET_CONFLICT')
    token = Path(getattr(settings, 'google_test_mvp_token_file', TEST_TOKEN_FILE))
    # Permit an absolute host/container prefix, but only the isolated directory.
    # resolve() rejects lexical traversal and symlink/junction escape without
    # opening the token. M01 may deliberately use this same isolated token.
    if (not token.is_absolute() or token.parts[-3:] != _TEST_TOKEN_SUFFIX
            or token.resolve().parts[-3:] != _TEST_TOKEN_SUFFIX):
        raise ValueError('WRITEBACK_TEST_TOKEN_CONFLICT')
    return WritebackPolicy(profile, targets, token)
