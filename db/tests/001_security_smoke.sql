\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
    row_one bigint;
    row_two bigint;
    candidate_one bigint;
    snapshot_one bigint;
    snapshot_two bigint;
    evidence_one bigint;
    foreign_project_field bigint;
BEGIN
    INSERT INTO projects (id, name, manufacturer) VALUES
        ('SMOKE_ONE', 'Smoke one', 'Test manufacturer'),
        ('SMOKE_TWO', 'Smoke two', 'Test manufacturer');

    BEGIN
        INSERT INTO product_rows (
            project_id, source_sheet_id, source_row_number, part_number,
            part_number_sha256, schema_sha256, input_snapshot, idempotency_key, status
        ) VALUES (
            'SMOKE_ONE', 1, 2, 'AB-001', repeat('0', 64), repeat('b', 64),
            '{"Part #":"AB-001"}'::jsonb, 'smoke-direct-ready', 'READY'
        );
        RAISE EXCEPTION 'Direct READY insert guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('must be inserted in RECEIVED state' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO product_rows (
        project_id, source_sheet_id, source_row_number, part_number,
        part_number_sha256, schema_sha256, input_snapshot, idempotency_key
    ) VALUES (
        'SMOKE_ONE', 1, 2, 'AB-001', repeat('0', 64), repeat('b', 64),
        '{"Part #":"AB-001"}'::jsonb, 'smoke-row-one'
    ) RETURNING id INTO row_one;

    INSERT INTO product_rows (
        project_id, source_sheet_id, source_row_number, part_number,
        part_number_sha256, schema_sha256, input_snapshot, idempotency_key
    ) VALUES (
        'SMOKE_TWO', 1, 2, 'XY-002', repeat('0', 64), repeat('c', 64),
        '{"Part #":"XY-002"}'::jsonb, 'smoke-row-two'
    ) RETURNING id INTO row_two;

    IF (SELECT part_number_sha256 FROM product_rows WHERE id = row_one)
       <> encode(sha256(convert_to('AB-001', 'UTF8')), 'hex') THEN
        RAISE EXCEPTION 'Server-side Part # hash is incorrect';
    END IF;

    BEGIN
        UPDATE product_rows SET schema_sha256 = repeat('d', 64) WHERE id = row_one;
        RAISE EXCEPTION 'Immutable input guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('Immutable row input changed' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    UPDATE product_rows SET status = 'INPUT_VALIDATED' WHERE id = row_one;
    UPDATE product_rows SET status = 'SEARCHING' WHERE id = row_one;
    UPDATE product_rows SET status = 'CANDIDATE_FOUND' WHERE id = row_one;
    UPDATE product_rows SET status = 'IDENTITY_REVIEW' WHERE id = row_one;

    INSERT INTO product_candidates (
        product_row_id, source_url, normalized_url, source_domain,
        source_type, rank, identity_status
    ) VALUES (
        row_one, 'https://manufacturer.example/ab-001',
        'https://manufacturer.example/ab-001', 'manufacturer.example',
        'OFFICIAL_PRODUCT_PAGE', 1, 'APPROVED'
    ) RETURNING id INTO candidate_one;

    INSERT INTO source_snapshots (
        product_row_id, candidate_id, source_url, source_type,
        retrieved_at, content_sha256, mime_type, local_locator
    ) VALUES (
        row_one, candidate_one, 'https://manufacturer.example/ab-001',
        'OFFICIAL_PRODUCT_PAGE', now(), repeat('d', 64), 'text/html',
        '/frozen/smoke-one.html'
    ) RETURNING id INTO snapshot_one;

    BEGIN
        UPDATE source_snapshots SET local_locator = '/changed' WHERE id = snapshot_one;
        RAISE EXCEPTION 'Frozen snapshot guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('Frozen source snapshot' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        UPDATE product_rows SET status = 'SOURCE_LOCKED' WHERE id = row_one;
        RAISE EXCEPTION 'Human transition approval guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires an unconsumed human approval' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO transition_approvals (
        product_row_id, from_state, to_state, reviewer, reason
    ) VALUES (
        row_one, 'IDENTITY_REVIEW', 'SOURCE_LOCKED', 'smoke-reviewer', 'exact product checked'
    );
    UPDATE product_rows SET status = 'SOURCE_LOCKED' WHERE id = row_one;
    UPDATE product_rows SET status = 'EXTRACTED' WHERE id = row_one;
    UPDATE product_rows SET status = 'AI_DRAFTED' WHERE id = row_one;
    UPDATE product_rows SET status = 'HUMAN_REVIEW' WHERE id = row_one;

    BEGIN
        UPDATE product_rows SET status = 'READY_FOR_QA' WHERE id = row_one;
        RAISE EXCEPTION 'Review transition approval guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires an unconsumed human approval' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO transition_approvals (
        product_row_id, from_state, to_state, reviewer, reason
    ) VALUES (
        row_one, 'HUMAN_REVIEW', 'READY_FOR_QA', 'smoke-reviewer', 'draft checked'
    );
    UPDATE product_rows SET status = 'READY_FOR_QA' WHERE id = row_one;

    BEGIN
        UPDATE product_rows SET status = 'READY' WHERE id = row_one;
        RAISE EXCEPTION 'Eight-gate READY guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires all 8 gates' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO row_gate_results (product_row_id, gate, status, evaluator)
    SELECT row_one, gate, 'PASS', 'smoke-validator'
    FROM (VALUES
        ('SCHEMA_LOCK'), ('IDENTITY'), ('SOURCE'), ('CONTENT'),
        ('CLASSIFICATION_MEASURES'), ('MEDIA_DOCS'), ('ROW_QA'), ('EXPORT')
    ) AS gates(gate);

    UPDATE product_rows SET status = 'READY' WHERE id = row_one;

    BEGIN
        UPDATE product_rows SET status = 'EXPORTED' WHERE id = row_one;
        RAISE EXCEPTION 'Export approval guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires an unconsumed human approval' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO transition_approvals (
        product_row_id, from_state, to_state, reviewer, reason
    ) VALUES (
        row_one, 'READY', 'EXPORTED', 'smoke-reviewer', 'export approved'
    );

    BEGIN
        UPDATE product_rows SET status = 'EXPORTED' WHERE id = row_one;
        RAISE EXCEPTION 'Reconciled export guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires a reconciled export manifest' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO source_snapshots (
        product_row_id, source_url, source_type, retrieved_at,
        content_sha256, mime_type, local_locator
    ) VALUES (
        row_two, 'https://manufacturer.example/xy-002', 'OFFICIAL_PRODUCT_PAGE',
        now(), repeat('e', 64), 'text/html', '/frozen/smoke-two.html'
    ) RETURNING id INTO snapshot_two;

    BEGIN
        INSERT INTO evidence (
            product_row_id, source_snapshot_id, field_name,
            source_url_or_file, source_type, supporting_excerpt, rule_version
        ) VALUES (
            row_one, snapshot_two, 'Name', 'https://manufacturer.example/xy-002',
            'OFFICIAL_PRODUCT_PAGE', 'Wrong product evidence', 'smoke-rule'
        );
        RAISE EXCEPTION 'Cross-row evidence guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('belongs to another product row' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name,
        source_url_or_file, source_type, supporting_excerpt, rule_version
    ) VALUES (
        row_one, snapshot_one, 'Name', 'https://manufacturer.example/ab-001',
        'OFFICIAL_PRODUCT_PAGE', 'Correct product evidence', 'smoke-rule'
    ) RETURNING id INTO evidence_one;

    BEGIN
        UPDATE evidence SET supporting_excerpt = 'Changed' WHERE id = evidence_one;
        RAISE EXCEPTION 'Append-only evidence guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO project_fields (
        project_id, sheet_id, header_row, column_index, raw_header,
        canonical_field, selection_mode, automation_mode
    ) VALUES (
        'SMOKE_ONE', 1, 1, 1, 'Name', 'Name', 'yes', 'S'
    ) RETURNING id INTO foreign_project_field;

    BEGIN
        INSERT INTO field_candidates (
            product_row_id, project_field_id, field_name, normalized_value,
            generation_method, rule_version
        ) VALUES (
            row_two, foreign_project_field, 'Name', '"Wrong project"'::jsonb,
            'AI', 'smoke-rule'
        );
        RAISE EXCEPTION 'Cross-project field guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('belongs to another project' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;
END
$$;

ROLLBACK;

SELECT
    (SELECT count(*) FROM workflow_states) AS workflow_states,
    (SELECT count(*) FROM workflow_transitions) AS workflow_transitions,
    (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public') AS public_tables,
    'SECURITY_SMOKE_OK' AS result;
