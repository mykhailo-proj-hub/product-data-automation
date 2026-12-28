\set ON_ERROR_STOP on

BEGIN;

DO $$
DECLARE
    rule_id bigint;
    import_run_id bigint;
    snapshot_id bigint;
    row_one bigint;
    row_two bigint;
    row_one_hash text;
    name_field_id bigint;
    attributes_field_id bigint;
    service_field_id bigint;
    wrong_snapshot_field_id bigint;
    context_id bigint;
    context_payload jsonb;
    context_hash text;
    adapter_id bigint;
    row_run_one bigint;
    row_run_two bigint;
    lease_one uuid;
    stale_lease uuid;
    resumed_lease uuid;
    discovery_job bigint;
    identity_job bigint;
    source_capture_job bigint;
    extraction_job bigint;
    ai_job bigint;
    qa_job bigint;
    candidate_id bigint;
    source_id bigint;
    fallback_source_id bigint;
    pdf_source_id bigint;
    evidence_id bigint;
    pdf_evidence_id bigint;
    field_candidate_id bigint;
    review_decision_id bigint;
    export_job bigint;
    export_id bigint;
    identity_decision_id bigint;
    claimed_attempt integer;
    was_resumed boolean;
BEGIN
    INSERT INTO rule_sets (
        version, rules_source_path, rules_sha256,
        selection_source_path, selection_sha256, payload
    ) VALUES (
        'adapter-runtime-smoke-rule', '/rules.xlsx', repeat('1', 64),
        '/selection.csv', repeat('2', 64), '{}'::jsonb
    ) RETURNING id INTO rule_id;

    INSERT INTO projects (id, name, manufacturer, active_rule_set_id) VALUES
        ('ADAPTER_SMOKE', 'Adapter smoke', 'Merrill', rule_id),
        ('ADAPTER_OTHER', 'Adapter other', 'Other', rule_id);

    INSERT INTO job_runs (
        project_id, job_type, idempotency_key, status, max_attempts, input
    ) VALUES (
        'ADAPTER_SMOKE', 'INPUT_IMPORT', repeat('3', 64),
        'RUNNING', 1, '{"safeSummaryOnly":true}'::jsonb
    ) RETURNING id INTO import_run_id;

    INSERT INTO input_snapshots (
        project_id, import_job_run_id, rule_set_id,
        source_kind, import_mode, source_locator, source_hash_kind,
        source_sha256, dataset_sha256, schema_sha256, mapping_version,
        source_sheet_id, source_sheet_title, header_row,
        scope, schema_payload, archive_path, archive_byte_size,
        source_data_row_count, imported_row_count, part_number_count,
        duplicate_part_number_count, decision, issue_summary,
        idempotency_key
    ) VALUES (
        'ADAPTER_SMOKE', import_run_id, rule_id,
        'CSV', 'HISTORICAL_PART_NUMBERS_ONLY', 'adapter.csv', 'RAW_BYTES_V1',
        repeat('4', 64), repeat('5', 64), repeat('6', 64), 'adapter-smoke-map',
        0, 'CSV', 1,
        '{"rowNumbers":[2,3]}'::jsonb,
        '{"format":"POSITIONAL_SCHEMA_V1","columns":[{"columnIndex":1,"rawHeader":"Part #"},{"columnIndex":2,"rawHeader":"Name"},{"columnIndex":3,"rawHeader":"Attributes"},{"columnIndex":4,"rawHeader":"UPC"}]}'::jsonb,
        'input_snapshots/adapter.csv', 10,
        2, 2, 2, 0, 'SAFE_TO_SNAPSHOT', '{}'::jsonb,
        repeat('7', 64)
    ) RETURNING id INTO snapshot_id;

    INSERT INTO project_fields (
        project_id, input_snapshot_id, sheet_id, header_row, column_index,
        raw_header, canonical_field, selection_mode, automation_mode,
        can_read, can_propose, ai_write_allowed, human_write_allowed,
        copy_on_snapshot, promotion_requires_approval, requires_review,
        can_write_after_approval, immutable
    ) VALUES
        ('ADAPTER_SMOKE', snapshot_id, 0, 1, 1,
         'Part #', 'Part #', 'yes', 'A',
         true, false, false, false, true, false, false, false, true),
        ('ADAPTER_SMOKE', snapshot_id, 0, 1, 2,
         'Name', 'Name', 'yes', 'S',
         true, true, true, true, true, true, true, true, false),
        ('ADAPTER_SMOKE', snapshot_id, 0, 1, 3,
         'Attributes', 'Attributes', 'yes', 'M',
         true, false, false, true, true, true, true, false, false),
        ('ADAPTER_SMOKE', snapshot_id, 0, 1, 4,
         'UPC', 'UPC', 'service', 'PRESERVE',
         true, false, false, false, true, false, false, false, true);

    SELECT id INTO name_field_id FROM project_fields
    WHERE input_snapshot_id = snapshot_id AND column_index = 2;
    SELECT id INTO attributes_field_id FROM project_fields
    WHERE input_snapshot_id = snapshot_id AND column_index = 3;
    SELECT id INTO service_field_id FROM project_fields
    WHERE input_snapshot_id = snapshot_id AND column_index = 4;

    INSERT INTO product_rows (
        project_id, input_snapshot_id, source_sheet_id, source_row_number,
        part_number, part_number_sha256, schema_sha256, input_snapshot,
        allowed_field_positions, idempotency_key
    ) VALUES (
        'ADAPTER_SMOKE', snapshot_id, 0, 2,
        'RP-001', repeat('0', 64), repeat('6', 64),
        '{"Part #":"RP-001","format":"ORDERED_CELLS_V1","cells":[]}'::jsonb,
        '[2,3]'::jsonb, repeat('8', 64)
    ) RETURNING id, part_number_sha256 INTO row_one, row_one_hash;

    INSERT INTO product_rows (
        project_id, input_snapshot_id, source_sheet_id, source_row_number,
        part_number, part_number_sha256, schema_sha256, input_snapshot,
        allowed_field_positions, idempotency_key
    ) VALUES (
        'ADAPTER_SMOKE', snapshot_id, 0, 3,
        'RP-002', repeat('0', 64), repeat('6', 64),
        '{"Part #":"RP-002","format":"ORDERED_CELLS_V1","cells":[]}'::jsonb,
        '[2,3]'::jsonb, repeat('9', 64)
    ) RETURNING id INTO row_two;

    UPDATE product_rows SET status = 'INPUT_VALIDATED' WHERE id IN (row_one, row_two);
    UPDATE job_runs
    SET status = 'SUCCEEDED', output = '{"safeSummaryOnly":true}'::jsonb,
        finished_at = now()
    WHERE id = import_run_id;

    context_payload := jsonb_build_object(
        'projectId', 'ADAPTER_SMOKE',
        'projectNotes', 'DB smoke test context',
        'identity', jsonb_build_object(
            'manufacturer', 'Merrill',
            'brandMapping', jsonb_build_object('Merrill', 'M10'),
            'partNumberMatching', jsonb_build_object(
                'unicodeNormalization', 'NFC',
                'trimOuterWhitespace', true,
                'caseInsensitive', true,
                'preserveHyphens', true,
                'preserveInternalWhitespace', true,
                'preserveLeadingZeroes', true,
                'ambiguousAction', 'REVIEW'
            )
        ),
        'fields', jsonb_build_array(
            jsonb_build_object('name', 'Part #', 'requirement', 'REQUIRED', 'automation', 'A', 'valueFormat', 'text', 'evidenceRequired', false, 'immutableInput', true),
            jsonb_build_object('name', 'Name', 'requirement', 'REQUIRED', 'automation', 'S', 'valueFormat', 'text', 'evidenceRequired', true, 'immutableInput', false),
            jsonb_build_object('name', 'Attributes', 'requirement', 'MANUAL_OPTIONAL', 'automation', 'M', 'valueFormat', 'manual', 'evidenceRequired', false, 'immutableInput', false)
        ),
        'dimensions', jsonb_build_object(
            'inputBasis', 'PRODUCT_ONLY', 'outputUnit', 'in',
            'mapping', 'SORT_DESCENDING',
            'outputOrder', jsonb_build_array('Length', 'Width', 'Height'),
            'ambiguousAction', 'REVIEW', 'emitUnitSuffix', false
        ),
        'sourcePolicy', jsonb_build_object(
            'tiers', jsonb_build_array(
                jsonb_build_object('tier', 'OFFICIAL', 'priority', 1, 'enabled', true, 'domains', jsonb_build_array('manufacturer.example'), 'includeSubdomains', true, 'requiresOfficialFailure', false, 'requiresHumanReview', false, 'requiresOfficialLinkOrRedirect', false),
                jsonb_build_object('tier', 'VERIFIED_FALLBACK', 'priority', 2, 'enabled', true, 'domains', jsonb_build_array('official-redirect.example'), 'includeSubdomains', false, 'requiresOfficialFailure', true, 'requiresHumanReview', true, 'requiresOfficialLinkOrRedirect', true),
                jsonb_build_object('tier', 'AUTHORIZED_DEALER', 'priority', 3, 'enabled', false, 'domains', jsonb_build_array(), 'includeSubdomains', false, 'requiresOfficialFailure', true, 'requiresHumanReview', true, 'requiresOfficialLinkOrRedirect', false)
            ),
            'allowUnlistedDomains', false,
            'conflictAction', 'HOLD'
        ),
        'originalWritebackEnabled', false
    );
    context_hash := encode(sha256(convert_to(canonical_jsonb(jsonb_build_object(
        'schemaVersion', 'PROJECT_CONTEXT_V1',
        'version', 'adapter-smoke-context-v1',
        'payload', context_payload
    )), 'UTF8')), 'hex');

    BEGIN
        INSERT INTO project_context_versions (
            project_id, rule_set_id, schema_version, context_version,
            context_sha256, context_payload, approved_by, approved_at
        ) VALUES (
            'ADAPTER_SMOKE', rule_id, 'PROJECT_CONTEXT_V1', 'bad-hash',
            repeat('0', 64), context_payload, 'smoke', now()
        );
        RAISE EXCEPTION 'Invalid Project Context hash was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('canonical hash mismatch' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO project_context_versions (
        project_id, rule_set_id, schema_version, context_version,
        context_sha256, context_payload, approved_by, approved_at
    ) VALUES (
        'ADAPTER_SMOKE', rule_id, 'PROJECT_CONTEXT_V1', 'adapter-smoke-context-v1',
        context_hash, context_payload, 'smoke', now()
    ) RETURNING id INTO context_id;

    BEGIN
        UPDATE project_context_versions SET approved_by = 'changed' WHERE id = context_id;
        RAISE EXCEPTION 'Approved Project Context was mutable';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO adapter_runs (
            project_id, input_snapshot_id, project_context_version_id,
            adapter_version, idempotency_key, approved_by, approved_at
        ) VALUES (
            'ADAPTER_OTHER', snapshot_id, context_id,
            'merrill-smoke-v1', repeat('a', 64), 'smoke', now()
        );
        RAISE EXCEPTION 'Cross-project adapter run was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('matching sealed snapshot' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO adapter_runs (
        project_id, input_snapshot_id, project_context_version_id,
        adapter_version, idempotency_key, approved_by, approved_at
    ) VALUES (
        'ADAPTER_SMOKE', snapshot_id, context_id,
        'merrill-smoke-v1', repeat('b', 64), 'smoke', now()
    ) RETURNING id INTO adapter_id;
    UPDATE adapter_runs SET status = 'RUNNING', current_stage = 'DISCOVERY'
    WHERE id = adapter_id;

    INSERT INTO adapter_row_runs (
        adapter_run_id, product_row_id, idempotency_key
    ) VALUES
        (adapter_id, row_one, repeat('c', 64)),
        (adapter_id, row_two, repeat('d', 64));
    SELECT id INTO row_run_one FROM adapter_row_runs
    WHERE adapter_run_id = adapter_id AND product_row_id = row_one;
    SELECT id INTO row_run_two FROM adapter_row_runs
    WHERE adapter_run_id = adapter_id AND product_row_id = row_two;

    SELECT claim.lease_token
    INTO lease_one
    FROM claim_adapter_row_run(row_run_one, 'worker-one', 300) AS claim;

    BEGIN
        UPDATE adapter_row_runs SET resume_count = 99 WHERE id = row_run_one;
        RAISE EXCEPTION 'Adapter row execution was mutable outside lease functions';
    EXCEPTION WHEN OTHERS THEN
        IF position('only through lease functions' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        PERFORM claim_adapter_row_run(row_run_one, 'worker-two', 300);
        RAISE EXCEPTION 'Active adapter row lease was stolen';
    EXCEPTION WHEN OTHERS THEN
        IF position('active lease' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('e', 64), 'RUNNING',
        adapter_id, row_run_one, context_id, 'DISCOVERY', '{}'::jsonb
    ) RETURNING id INTO discovery_job;

    BEGIN
        INSERT INTO product_candidates (
            product_row_id, source_url, normalized_url, source_domain,
            source_type, rank, part_seen, created_by_job_run_id, source_tier
        ) VALUES (
            row_one, 'https://evil.example/rp-001', 'https://evil.example/rp-001',
            'evil.example', 'OFFICIAL_PRODUCT_PAGE', 1, 'RP-001', discovery_job, 'OFFICIAL'
        );
        RAISE EXCEPTION 'Unallowlisted candidate domain was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('not approved by Project Context' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO product_candidates (
        product_row_id, source_url, normalized_url, source_domain,
        source_type, rank, part_seen, created_by_job_run_id, source_tier
    ) VALUES (
        row_one, 'https://manufacturer.example/rp-001',
        'https://manufacturer.example/rp-001', 'manufacturer.example',
        'OFFICIAL_PRODUCT_PAGE', 1, 'rp-001', discovery_job, 'OFFICIAL'
    ) RETURNING id INTO candidate_id;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('f', 64), 'RUNNING',
        adapter_id, row_run_one, context_id, 'IDENTITY', '{}'::jsonb
    ) RETURNING id INTO identity_job;

    BEGIN
        INSERT INTO source_snapshots (
            product_row_id, candidate_id, source_url, source_type,
            retrieved_at, content_sha256, mime_type, local_locator,
            created_by_job_run_id, source_domain, source_tier
        ) VALUES (
            row_one, candidate_id, 'https://evil.example/rp-001',
            'OFFICIAL_PRODUCT_PAGE', now(), repeat('a', 64), 'text/html',
            '/frozen/evil.html', identity_job, 'evil.example', 'OFFICIAL'
        );
        RAISE EXCEPTION 'Unallowlisted source snapshot domain was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('not approved by Project Context' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO source_snapshots (
        product_row_id, candidate_id, source_url, source_type,
        retrieved_at, content_sha256, mime_type, local_locator,
        created_by_job_run_id, source_domain, source_tier
    ) VALUES (
        row_one, candidate_id, 'https://manufacturer.example/rp-001',
        'OFFICIAL_PRODUCT_PAGE', now(), repeat('b', 64), 'text/html',
        '/frozen/rp-001.html', identity_job, 'manufacturer.example', 'OFFICIAL'
    ) RETURNING id INTO source_id;

    BEGIN
        INSERT INTO source_snapshots (
            product_row_id, candidate_id, source_url, source_type,
            retrieved_at, content_sha256, mime_type, local_locator, metadata,
            created_by_job_run_id, source_domain, source_tier
        ) VALUES (
            row_one, candidate_id, 'https://official-redirect.example/rp-001',
            'OFFICIAL_REDIRECT', now(), repeat('c', 64), 'text/html',
            '/frozen/fallback-missing-proof.html', '{}'::jsonb,
            identity_job, 'official-redirect.example', 'VERIFIED_FALLBACK'
        );
        RAISE EXCEPTION 'Fallback source without official link/redirect proof was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('approved official redirect policy' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO source_snapshots (
        product_row_id, candidate_id, source_url, source_type,
        retrieved_at, content_sha256, mime_type, local_locator, metadata,
        created_by_job_run_id, source_domain, source_tier
    ) VALUES (
        row_one, candidate_id, 'https://official-redirect.example/rp-001',
        'OFFICIAL_REDIRECT', now(), repeat('d', 64), 'text/html',
        '/frozen/fallback-proved.html',
        '{"officialLinkOrRedirect":true,"officialOriginDomain":"manufacturer.example"}'::jsonb,
        identity_job, 'official-redirect.example', 'VERIFIED_FALLBACK'
    ) RETURNING id INTO fallback_source_id;

    BEGIN
        INSERT INTO candidate_identity_decisions (
            adapter_row_run_id, candidate_id, source_snapshot_id, decision,
            match_kind, expected_part_sha256, observed_part, supporting_excerpt, method,
            reason, created_by_job_run_id
        ) VALUES (
            row_run_one, candidate_id, fallback_source_id, 'APPROVED',
            'EXACT', row_one_hash, 'RP-001', 'Part # RP-001', 'DETERMINISTIC',
            'fallback without review', identity_job
        );
        RAISE EXCEPTION 'Fallback identity was approved without human review';
    EXCEPTION WHEN OTHERS THEN
        IF position('requires a human reviewer' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO candidate_identity_decisions (
            adapter_row_run_id, candidate_id, source_snapshot_id, decision,
            match_kind, expected_part_sha256, observed_part, supporting_excerpt, method,
            reason, created_by_job_run_id
        ) VALUES (
            row_run_one, candidate_id, source_id, 'APPROVED',
            'EXACT', row_one_hash, 'RP001', 'Part # RP001', 'DETERMINISTIC',
            'wrong hyphen', identity_job
        );
        RAISE EXCEPTION 'Non-matching Part # identity was approved';
    EXCEPTION WHEN OTHERS THEN
        IF position('normalized-exact Part #' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO candidate_identity_decisions (
        adapter_row_run_id, candidate_id, source_snapshot_id, decision,
        match_kind, expected_part_sha256, observed_part, supporting_excerpt, method,
        reason, created_by_job_run_id
    ) VALUES (
        row_run_one, candidate_id, source_id, 'APPROVED',
        'EXACT', row_one_hash, ' rp-001 ', 'Part # rp-001', 'DETERMINISTIC',
        'normalized exact match', identity_job
    ) RETURNING id INTO identity_decision_id;

    BEGIN
        UPDATE product_candidates SET model_seen = 'changed' WHERE id = candidate_id;
        RAISE EXCEPTION 'Candidate with identity decision was mutable';
    EXCEPTION WHEN OTHERS THEN
        IF position('identity decision is immutable' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO candidate_identity_decisions (
            adapter_row_run_id, candidate_id, source_snapshot_id, decision,
            match_kind, expected_part_sha256, observed_part, supporting_excerpt, method,
            reason, created_by_job_run_id
        ) VALUES (
            row_run_one, candidate_id, source_id, 'APPROVED',
            'EXACT', row_one_hash, 'RP-001', 'Part # RP-001', 'DETERMINISTIC',
            'duplicate approval', identity_job
        );
        RAISE EXCEPTION 'Second approved identity was accepted for one adapter row run';
    EXCEPTION WHEN unique_violation THEN
        NULL;
    END;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('7', 64), 'RUNNING',
        adapter_id, row_run_one, context_id, 'SOURCE_CAPTURE', '{}'::jsonb
    ) RETURNING id INTO source_capture_job;

    INSERT INTO source_snapshots (
        product_row_id, candidate_id, source_url, source_type,
        retrieved_at, content_sha256, mime_type, local_locator,
        created_by_job_run_id, source_domain, source_tier
    ) VALUES (
        row_one, candidate_id, 'https://manufacturer.example/catalog.pdf',
        'PDF', now(), repeat('e', 64), 'application/pdf',
        '/frozen/catalog.pdf', source_capture_job,
        'manufacturer.example', 'OFFICIAL'
    ) RETURNING id INTO pdf_source_id;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('0', 64), 'RUNNING',
        adapter_id, row_run_one, context_id, 'EXTRACTION', '{}'::jsonb
    ) RETURNING id INTO extraction_job;

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version, created_by_job_run_id,
        claim_status, claim_scope
    ) VALUES (
        row_one, pdf_source_id, 'Weight',
        'https://manufacturer.example/catalog.pdf', 'OFFICIAL_PDF',
        'Part #: RP-001 | Weight: 5 lb', 'smoke-rule', extraction_job,
        'LEGACY_UNVERIFIED', 'EXACT_VARIANT'
    ) RETURNING id INTO pdf_evidence_id;

    BEGIN
        INSERT INTO evidence (
            product_row_id, source_snapshot_id, field_name, source_url_or_file,
            source_type, supporting_excerpt, rule_version, created_by_job_run_id,
            claim_status, claim_scope
        ) VALUES (
            row_one, pdf_source_id, 'Weight',
            'https://manufacturer.example/catalog.pdf', 'OFFICIAL_PDF',
            'Part #: RP-001 | Weight: 5 lb', 'smoke-rule', extraction_job,
            'SUPPORTED_CURRENT', 'EXACT_VARIANT'
        );
        RAISE EXCEPTION 'PDF evidence was supported without applicability approval';
    EXCEPTION WHEN OTHERS THEN
        IF position('applicability' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('8', 64), 'RUNNING',
        adapter_id, row_run_one, context_id, 'QA', '{}'::jsonb
    ) RETURNING id INTO qa_job;

    INSERT INTO source_applicability_decisions (
        adapter_row_run_id, candidate_id, source_snapshot_id, decision,
        claim_scope, supporting_excerpt, method, reviewer, reason,
        created_by_job_run_id
    ) VALUES (
        row_run_one, candidate_id, pdf_source_id, 'APPROVED',
        'EXACT_VARIANT', 'Part #: RP-001 | Weight: 5 lb', 'HUMAN',
        'smoke', 'Exact PDF row and header mapping reviewed', qa_job
    );

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version, created_by_job_run_id,
        claim_status, claim_scope
    ) VALUES (
        row_one, pdf_source_id, 'Weight',
        'https://manufacturer.example/catalog.pdf', 'OFFICIAL_PDF',
        'Part #: RP-001 | Weight: 5 lb', 'smoke-rule', extraction_job,
        'SUPPORTED_CURRENT', 'EXACT_VARIANT'
    );

    INSERT INTO evidence (
        product_row_id, source_snapshot_id, field_name, source_url_or_file,
        source_type, supporting_excerpt, rule_version, created_by_job_run_id,
        claim_status, claim_scope
    ) VALUES (
        row_one, source_id, 'Name', 'https://manufacturer.example/rp-001',
        'OFFICIAL_PRODUCT_PAGE', 'Merrill RP-001 Product', 'smoke-rule', extraction_job,
        'SUPPORTED_CURRENT', 'EXACT_VARIANT'
    ) RETURNING id INTO evidence_id;

    INSERT INTO project_fields (
        project_id, sheet_id, header_row, column_index, raw_header,
        canonical_field, selection_mode, automation_mode,
        can_propose, ai_write_allowed, human_write_allowed,
        can_write_after_approval
    ) VALUES (
        'ADAPTER_SMOKE', 0, 1, 99, 'Name legacy',
        'Name', 'yes', 'S', true, true, true, true
    ) RETURNING id INTO wrong_snapshot_field_id;

    BEGIN
        INSERT INTO field_candidates (
            product_row_id, project_field_id, field_name, normalized_value,
            generation_method, rule_version, created_by_job_run_id
        ) VALUES (
            row_one, wrong_snapshot_field_id, 'Name', '"Wrong snapshot"'::jsonb,
            'DETERMINISTIC', 'smoke-rule', extraction_job
        );
        RAISE EXCEPTION 'Cross-snapshot field candidate was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('same snapshot/project field' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO job_runs (
        project_id, product_row_id, job_type, idempotency_key, status,
        adapter_run_id, adapter_row_run_id, project_context_version_id,
        stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', row_one, 'ADAPTER_STAGE', repeat('a', 63) || '1', 'RUNNING',
        adapter_id, row_run_one, context_id, 'AI_DRAFT', '{}'::jsonb
    ) RETURNING id INTO ai_job;

    BEGIN
        INSERT INTO field_candidates (
            product_row_id, project_field_id, field_name, normalized_value,
            generation_method, rule_version, created_by_job_run_id
        ) VALUES (
            row_one, attributes_field_id, 'Attributes', '"generated"'::jsonb,
            'AI', 'smoke-rule', ai_job
        );
        RAISE EXCEPTION 'Manual Attributes field accepted AI output';
    EXCEPTION WHEN OTHERS THEN
        IF position('does not allow proposals' in SQLERRM) = 0
           AND position('does not allow automatic output' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO field_candidates (
            product_row_id, project_field_id, field_name, normalized_value,
            generation_method, rule_version, created_by_job_run_id
        ) VALUES (
            row_one, service_field_id, 'UPC', '"123"'::jsonb,
            'AI', 'smoke-rule', ai_job
        );
        RAISE EXCEPTION 'Service field accepted AI output';
    EXCEPTION WHEN OTHERS THEN
        IF position('allowed-field set' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO field_candidates (
        product_row_id, project_field_id, field_name, normalized_value,
        generation_method, rule_version, created_by_job_run_id
    ) VALUES (
        row_one, name_field_id, 'Name', '"Merrill RP-001 Product"'::jsonb,
        'AI', 'smoke-rule', ai_job
    ) RETURNING id INTO field_candidate_id;

    INSERT INTO field_candidate_evidence (field_candidate_id, evidence_id)
    VALUES (field_candidate_id, evidence_id);
    INSERT INTO review_decisions (
        product_row_id, field_candidate_id, reviewer, decision,
        approved_value, reason
    ) VALUES (
        row_one, field_candidate_id, 'smoke', 'APPROVED',
        '"Merrill RP-001 Product"'::jsonb, 'field checked'
    ) RETURNING id INTO review_decision_id;

    INSERT INTO job_runs (
        project_id, job_type, idempotency_key, status,
        adapter_run_id, project_context_version_id, stage_code, input
    ) VALUES (
        'ADAPTER_SMOKE', 'ADAPTER_STAGE', repeat('a', 62) || '22', 'RUNNING',
        adapter_id, context_id, 'EXPORT', '{}'::jsonb
    ) RETURNING id INTO export_job;
    INSERT INTO export_runs (
        project_id, original_revision_before, schema_sha256_before,
        row_count_before, adapter_run_id, project_context_version_id,
        created_by_job_run_id
    ) VALUES (
        'ADAPTER_SMOKE', 'smoke-revision', repeat('6', 64), 2,
        adapter_id, context_id, export_job
    ) RETURNING id INTO export_id;

    BEGIN
        INSERT INTO export_cells (
            export_run_id, product_row_id, project_field_id,
            review_decision_id, a1_range, approved_value
        ) VALUES (
            export_id, row_one, attributes_field_id,
            review_decision_id, 'C2', '"wrong field"'::jsonb
        );
        RAISE EXCEPTION 'Review decision authorized a different export field';
    EXCEPTION WHEN OTHERS THEN
        IF position('same run/snapshot/field approval' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO export_cells (
        export_run_id, product_row_id, project_field_id,
        review_decision_id, a1_range, approved_value
    ) VALUES (
        export_id, row_one, name_field_id,
        review_decision_id, 'B2', '"Merrill RP-001 Product"'::jsonb
    );

    BEGIN
        INSERT INTO api_usage (
            project_id, product_row_id, job_run_id, provider, model
        ) VALUES (
            'ADAPTER_OTHER', row_one, ai_job, 'openai', 'smoke-model'
        );
        RAISE EXCEPTION 'Cross-project API usage was accepted';
    EXCEPTION WHEN OTHERS THEN
        IF position('must match its adapter job' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        PERFORM finish_adapter_row_run(row_run_one, gen_random_uuid(), 'SUCCEEDED');
        RAISE EXCEPTION 'Stale lease token completed adapter row';
    EXCEPTION WHEN OTHERS THEN
        IF position('stale or expired lease' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;
    PERFORM finish_adapter_row_run(row_run_one, lease_one, 'SUCCEEDED');

    SELECT claim.lease_token
    INTO stale_lease
    FROM claim_adapter_row_run(row_run_two, 'crash-worker', 1) AS claim;
    PERFORM pg_sleep(1.1);
    SELECT claim.lease_token, claim.attempt, claim.resumed
    INTO resumed_lease, claimed_attempt, was_resumed
    FROM claim_adapter_row_run(row_run_two, 'resume-worker', 300) AS claim;
    IF claimed_attempt <> 2 OR NOT was_resumed THEN
        RAISE EXCEPTION 'Expired adapter row lease was not resumed as attempt 2';
    END IF;
    BEGIN
        PERFORM finish_adapter_row_run(row_run_two, stale_lease, 'SUCCEEDED');
        RAISE EXCEPTION 'Worker with stale crash lease completed adapter row';
    EXCEPTION WHEN OTHERS THEN
        IF position('stale or expired lease' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;
    PERFORM finish_adapter_row_run(row_run_two, resumed_lease, 'SUCCEEDED');

    IF (SELECT resume_count FROM adapter_row_runs WHERE id = row_run_two) <> 1 THEN
        RAISE EXCEPTION 'Adapter row resume_count was not persisted';
    END IF;
END
$$;

ROLLBACK;

SELECT 'PROJECT_CONTEXT_ADAPTER_RUNTIME_SMOKE_OK' AS result;
