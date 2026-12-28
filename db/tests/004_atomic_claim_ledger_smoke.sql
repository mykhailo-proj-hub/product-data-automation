\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
    row_id bigint;
    candidate_id bigint;
    snapshot_id bigint;
    supported_evidence_id bigint;
    legacy_evidence_id bigint;
    conflict_evidence_id bigint;
    name_candidate_id bigint;
    description_candidate_id bigint;
BEGIN
    INSERT INTO projects (id, name, manufacturer)
    VALUES ('ATOMIC_SMOKE', 'Atomic claim smoke', 'Test manufacturer');

    INSERT INTO product_rows (
        project_id, source_sheet_id, source_row_number, part_number,
        part_number_sha256, schema_sha256, input_snapshot, idempotency_key
    ) VALUES (
        'ATOMIC_SMOKE', 1, 2, 'SAFE-001', repeat('0', 64), repeat('1', 64),
        '{"Part #":"SAFE-001"}'::jsonb, 'atomic-smoke-row'
    ) RETURNING id INTO row_id;

    INSERT INTO product_candidates (
        product_row_id, source_url, normalized_url, source_domain,
        source_type, rank, identity_status, source_tier
    ) VALUES (
        row_id, 'https://manufacturer.example/safe-001',
        'https://manufacturer.example/safe-001', 'manufacturer.example',
        'OFFICIAL_PRODUCT_PAGE', 1, 'APPROVED', 'OFFICIAL'
    ) RETURNING id INTO candidate_id;

    INSERT INTO source_snapshots (
        product_row_id, candidate_id, source_url, source_type,
        retrieved_at, content_sha256, mime_type, local_locator,
        source_domain, source_tier
    ) VALUES (
        row_id, candidate_id, 'https://manufacturer.example/safe-001',
        'OFFICIAL_PRODUCT_PAGE', now(), repeat('2', 64), 'text/html',
        '/frozen/atomic-safe-001.html', 'manufacturer.example', 'OFFICIAL'
    ) RETURNING id INTO snapshot_id;

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version, claim_status, claim_scope
    ) VALUES (
        row_id, snapshot_id, 'Name', 'https://manufacturer.example/safe-001',
        'OFFICIAL_PRODUCT_PAGE', 'SAFE-001 Product', 'atomic-smoke-rule',
        'SUPPORTED_CURRENT', 'EXACT_VARIANT'
    ) RETURNING id INTO supported_evidence_id;

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version
    ) VALUES (
        row_id, snapshot_id, 'Name', 'historical-teacher.csv',
        'HISTORICAL_REFERENCE', 'Old accepted title', 'atomic-smoke-rule'
    ) RETURNING id INTO legacy_evidence_id;

    IF (SELECT claim_status FROM evidence WHERE id = legacy_evidence_id)
       <> 'LEGACY_UNVERIFIED' THEN
        RAISE EXCEPTION 'Historical evidence did not default to LEGACY_UNVERIFIED';
    END IF;

    BEGIN
        INSERT INTO evidence (
            product_row_id, source_snapshot_id, field_name, source_url_or_file,
            source_type, supporting_excerpt, rule_version, claim_status,
            claim_scope
        ) VALUES (
            row_id, snapshot_id, 'Description',
            'https://manufacturer.example/safe-001', 'OFFICIAL_PRODUCT_PAGE',
            'Series description', 'atomic-smoke-rule', 'SUPPORTED_CURRENT',
            'FAMILY_SERIES'
        );
        RAISE EXCEPTION 'Unreviewed family evidence was accepted as supported';
    EXCEPTION WHEN check_violation THEN
        NULL;
    END;

    BEGIN
        INSERT INTO evidence (
            product_row_id, source_snapshot_id, field_name, source_url_or_file,
            source_type, supporting_excerpt, rule_version, claim_status,
            claim_scope
        ) VALUES (
            row_id, snapshot_id, 'Description', 'archived-official.pdf',
            'OFFICIAL_PDF', 'Archived description', 'atomic-smoke-rule',
            'SUPPORTED_ARCHIVED_OFFICIAL', 'EXACT_VARIANT'
        );
        RAISE EXCEPTION 'Unapproved archived evidence was accepted as supported';
    EXCEPTION WHEN check_violation THEN
        NULL;
    END;

    INSERT INTO project_fields (
        project_id, sheet_id, header_row, column_index, raw_header,
        canonical_field, selection_mode, automation_mode,
        can_propose, ai_write_allowed, human_write_allowed,
        can_write_after_approval
    ) VALUES (
        'ATOMIC_SMOKE', 1, 1, 1, 'Name', 'Name', 'yes', 'S',
        true, true, true, true
    );

    INSERT INTO project_fields (
        project_id, sheet_id, header_row, column_index, raw_header,
        canonical_field, selection_mode, automation_mode,
        can_propose, ai_write_allowed, human_write_allowed,
        can_write_after_approval
    ) VALUES (
        'ATOMIC_SMOKE', 1, 1, 2, 'Description', 'Description', 'yes', 'S',
        true, true, true, true
    );

    INSERT INTO field_candidates (
        product_row_id, project_field_id, field_name, normalized_value,
        generation_method, review_status, rule_version
    )
    SELECT row_id, id, 'Name', '"SAFE-001 Product"'::jsonb,
           'AI', 'APPROVED', 'atomic-smoke-rule'
    FROM project_fields
    WHERE project_id = 'ATOMIC_SMOKE' AND canonical_field = 'Name'
    RETURNING id INTO name_candidate_id;

    INSERT INTO field_candidates (
        product_row_id, project_field_id, field_name, normalized_value,
        generation_method, review_status, rule_version
    )
    SELECT row_id, id, 'Description', '"Description"'::jsonb,
           'AI', 'PROPOSED', 'atomic-smoke-rule'
    FROM project_fields
    WHERE project_id = 'ATOMIC_SMOKE' AND canonical_field = 'Description'
    RETURNING id INTO description_candidate_id;

    BEGIN
        INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
        VALUES (description_candidate_id, supported_evidence_id);
        RAISE EXCEPTION 'Cross-field atomic evidence link was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('field scope does not match' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
    VALUES (name_candidate_id, legacy_evidence_id);

    BEGIN
        UPDATE product_rows SET status = 'READY' WHERE id = row_id;
        RAISE EXCEPTION 'READY accepted a field supported only by historical evidence';
    EXCEPTION WHEN OTHERS THEN
        IF position('without supported atomic evidence' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
    VALUES (name_candidate_id, supported_evidence_id);

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version, claim_status, claim_scope
    ) VALUES (
        row_id, snapshot_id, 'Name', 'https://manufacturer.example/safe-001',
        'OFFICIAL_PRODUCT_PAGE', 'Conflicting product title', 'atomic-smoke-rule',
        'CONFLICT', 'EXACT_VARIANT'
    ) RETURNING id INTO conflict_evidence_id;
    INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
    VALUES (name_candidate_id, conflict_evidence_id);

    BEGIN
        UPDATE product_rows SET status = 'READY' WHERE id = row_id;
        RAISE EXCEPTION 'READY accepted an unresolved atomic evidence conflict';
    EXCEPTION WHEN OTHERS THEN
        IF position('unresolved atomic evidence conflicts' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        DELETE FROM field_candidate_evidence
        WHERE field_candidate_id = name_candidate_id
          AND evidence_id = legacy_evidence_id;
        RAISE EXCEPTION 'Atomic evidence link was not append-only';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;
END
$$;

ROLLBACK;

SELECT 'ATOMIC_CLAIM_LEDGER_SMOKE_OK' AS result;
