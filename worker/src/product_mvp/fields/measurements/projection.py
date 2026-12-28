"""The run fixes the measurement semantics, independently of later deployments."""

LEGACY = 'PHYSICAL_MEASUREMENTS_V8_SOLD_UNIT_FIRST'
CURRENT = 'PHYSICAL_MEASUREMENTS_V9_MASS_SCOPE'
PIN = 'measurementProjectionVersion'


def require_version(value):
    if value not in (LEGACY, CURRENT):
        raise ValueError('MEASUREMENT_PROJECTION_UNSUPPORTED')
    return value


def recorded_version(scope):
    """The immutable pre-versioning adapter_runs.scope format is V8."""
    if not isinstance(scope, dict):
        raise ValueError('MEASUREMENT_PROJECTION_SCOPE_REQUIRED')
    return require_version(scope.get(PIN, LEGACY))
