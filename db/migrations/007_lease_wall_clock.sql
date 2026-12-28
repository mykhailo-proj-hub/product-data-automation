BEGIN;

-- Lease expiry must use wall-clock time. PostgreSQL now() is fixed at the
-- transaction start and therefore cannot observe expiry during a long-running
-- transaction or the recovery smoke test.
CREATE OR REPLACE FUNCTION claim_adapter_row_run(
    requested_row_run_id bigint,
    worker_name text,
    lease_seconds integer DEFAULT 300
)
RETURNS TABLE (
    adapter_row_run_id bigint,
    lease_token uuid,
    attempt integer,
    resumed boolean
)
LANGUAGE plpgsql
AS $$
DECLARE
    current_row adapter_row_runs%ROWTYPE;
    was_resumed boolean;
    observed_at timestamptz;
BEGIN
    IF btrim(COALESCE(worker_name, '')) = '' THEN
        RAISE EXCEPTION 'worker_name is required';
    END IF;
    IF lease_seconds < 1 OR lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease_seconds must be between 1 and 3600';
    END IF;

    SELECT * INTO current_row
    FROM adapter_row_runs
    WHERE id = requested_row_run_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Adapter row run not found';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM adapter_runs
        WHERE id = current_row.adapter_run_id AND status = 'RUNNING'
    ) THEN
        RAISE EXCEPTION 'Parent adapter run must be RUNNING before row claim';
    END IF;

    observed_at := clock_timestamp();
    was_resumed := current_row.status = 'RUNNING';
    IF current_row.status = 'RUNNING'
       AND current_row.lease_expires_at > observed_at THEN
        RAISE EXCEPTION 'Adapter row run already has an active lease';
    END IF;
    IF current_row.status NOT IN ('QUEUED', 'RUNNING') THEN
        RAISE EXCEPTION 'Adapter row run is not claimable from status %', current_row.status;
    END IF;
    IF was_resumed AND current_row.attempt >= current_row.max_attempts THEN
        RAISE EXCEPTION 'Adapter row run exhausted max_attempts';
    END IF;

    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET status = 'RUNNING',
        attempt = CASE WHEN was_resumed THEN current_row.attempt + 1 ELSE current_row.attempt END,
        resume_count = current_row.resume_count + CASE WHEN was_resumed THEN 1 ELSE 0 END,
        lease_owner = worker_name,
        lease_token = gen_random_uuid(),
        lease_acquired_at = observed_at,
        heartbeat_at = observed_at,
        lease_expires_at = observed_at + make_interval(secs => lease_seconds),
        started_at = COALESCE(current_row.started_at, observed_at),
        finished_at = NULL
    WHERE id = requested_row_run_id
    RETURNING id, adapter_row_runs.lease_token, adapter_row_runs.attempt, was_resumed
    INTO adapter_row_run_id, lease_token, attempt, resumed;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    RETURN NEXT;
END;
$$;

CREATE OR REPLACE FUNCTION heartbeat_adapter_row_run(
    requested_row_run_id bigint,
    expected_lease_token uuid,
    lease_seconds integer DEFAULT 300
)
RETURNS timestamptz
LANGUAGE plpgsql
AS $$
DECLARE
    new_expiry timestamptz;
    observed_at timestamptz;
BEGIN
    IF lease_seconds < 1 OR lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease_seconds must be between 1 and 3600';
    END IF;
    observed_at := clock_timestamp();
    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET heartbeat_at = observed_at,
        lease_expires_at = observed_at + make_interval(secs => lease_seconds)
    WHERE id = requested_row_run_id
      AND status = 'RUNNING'
      AND lease_token = expected_lease_token
      AND lease_expires_at > observed_at
    RETURNING lease_expires_at INTO new_expiry;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    IF new_expiry IS NULL THEN
        RAISE EXCEPTION 'Adapter row heartbeat rejected for stale or expired lease';
    END IF;
    RETURN new_expiry;
END;
$$;

CREATE OR REPLACE FUNCTION finish_adapter_row_run(
    requested_row_run_id bigint,
    expected_lease_token uuid,
    final_status text,
    final_error jsonb DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
AS $$
DECLARE
    updated_id bigint;
    observed_at timestamptz;
BEGIN
    IF final_status NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED') THEN
        RAISE EXCEPTION 'Invalid final adapter row status';
    END IF;
    observed_at := clock_timestamp();
    PERFORM set_config('app.adapter_lease_mutation', 'on', true);
    UPDATE adapter_row_runs
    SET status = final_status,
        error = final_error,
        lease_owner = NULL,
        lease_token = NULL,
        lease_acquired_at = NULL,
        lease_expires_at = NULL,
        heartbeat_at = NULL,
        finished_at = observed_at
    WHERE id = requested_row_run_id
      AND status = 'RUNNING'
      AND lease_token = expected_lease_token
      AND lease_expires_at > observed_at
    RETURNING id INTO updated_id;
    PERFORM set_config('app.adapter_lease_mutation', 'off', true);
    IF updated_id IS NULL THEN
        RAISE EXCEPTION 'Adapter row completion rejected for stale or expired lease';
    END IF;
    RETURN true;
END;
$$;

INSERT INTO schema_versions (version, description)
VALUES (7, 'Use wall-clock time for crash-safe adapter row leases')
ON CONFLICT (version) DO NOTHING;

COMMIT;
