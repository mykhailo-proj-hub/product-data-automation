BEGIN;

DO $$
DECLARE
    rule_id bigint;
    run_id bigint;
    snapshot_id bigint;
    row_id bigint;
    field_id bigint;
    legacy_field_id bigint;
BEGIN
    INSERT INTO rule_sets (
        version, rules_source_path, rules_sha256,
        selection_source_path, selection_sha256, payload
    ) VALUES (
        'snapshot-smoke-rule', '/rules.xlsx', repeat('1', 64),
        '/selection.csv', repeat('2', 64), '{}'::jsonb
    ) RETURNING id INTO rule_id;

    INSERT INTO projects (id, name, manufacturer, active_rule_set_id)
    VALUES ('SNAPSHOT_SMOKE', 'Snapshot smoke', 'Smoke Manufacturer', rule_id);

    INSERT INTO job_runs (
        project_id, job_type, idempotency_key, status, max_attempts, input
    ) VALUES (
        'SNAPSHOT_SMOKE', 'INPUT_IMPORT', repeat('3', 64),
        'RUNNING', 1, '{"safeSummaryOnly":true}'::jsonb
    ) RETURNING id INTO run_id;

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
        'SNAPSHOT_SMOKE', run_id, rule_id,
        'CSV', 'HISTORICAL_PART_NUMBERS_ONLY', 'smoke.csv', 'RAW_BYTES_V1',
        repeat('4', 64), repeat('5', 64), repeat('6', 64), 'smoke-mapping',
        0, 'CSV', 1,
        '{"rowNumbers":[2]}'::jsonb,
        '{"format":"POSITIONAL_SCHEMA_V1","columns":[{"columnIndex":1,"rawHeader":"Part #"}]}'::jsonb,
        'input_snapshots/smoke.csv', 10,
        1, 1, 1, 0, 'SAFE_TO_SNAPSHOT', '{}'::jsonb,
        repeat('7', 64)
    ) RETURNING id INTO snapshot_id;

    INSERT INTO project_fields (
        project_id, input_snapshot_id, sheet_id, header_row,
        column_index, raw_header, canonical_field,
        selection_mode, automation_mode, immutable
    ) VALUES (
        'SNAPSHOT_SMOKE', snapshot_id, 0, 1,
        1, 'Part #', 'Part #', 'yes', 'A', true
    ) RETURNING id INTO field_id;

    INSERT INTO product_rows (
        project_id, input_snapshot_id, source_sheet_id,
        source_row_number, part_number, part_number_sha256,
        schema_sha256, input_snapshot, allowed_field_positions,
        idempotency_key
    ) VALUES (
        'SNAPSHOT_SMOKE', snapshot_id, 0,
        2, 'SMOKE-001', repeat('0', 64), repeat('6', 64),
        '{"Part #":"SMOKE-001","format":"ORDERED_CELLS_V1","cells":[]}'::jsonb,
        '[]'::jsonb, repeat('8', 64)
    ) RETURNING id INTO row_id;

    UPDATE product_rows SET status = 'INPUT_VALIDATED' WHERE id = row_id;

    BEGIN
        INSERT INTO product_rows (
            project_id, input_snapshot_id, source_sheet_id,
            source_row_number, part_number, part_number_sha256,
            schema_sha256, input_snapshot, idempotency_key
        ) VALUES (
            'SNAPSHOT_SMOKE', snapshot_id, 0,
            3, 'SMOKE-001', repeat('0', 64), repeat('6', 64),
            '{"Part #":"SMOKE-001"}'::jsonb, repeat('b', 64)
        );
        RAISE EXCEPTION 'Duplicate snapshot Part # was accepted';
    EXCEPTION WHEN unique_violation THEN
        NULL;
    END;

    BEGIN
        UPDATE job_runs SET job_type = 'CHANGED' WHERE id = run_id;
        RAISE EXCEPTION 'Referenced import job provenance was mutable';
    EXCEPTION WHEN OTHERS THEN
        IF position('provenance is immutable' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    UPDATE job_runs
    SET status = 'SUCCEEDED',
        output = '{"safeSummaryOnly":true}'::jsonb,
        finished_at = now()
    WHERE id = run_id;

    BEGIN
        UPDATE job_runs
        SET output = '{"changed":true}'::jsonb
        WHERE id = run_id;
        RAISE EXCEPTION 'Terminal import job was mutable';
    EXCEPTION WHEN OTHERS THEN
        IF position('RUNNING to SUCCEEDED sealing' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO project_fields (
            project_id, input_snapshot_id, sheet_id, header_row,
            column_index, raw_header, canonical_field,
            selection_mode, automation_mode
        ) VALUES (
            'SNAPSHOT_SMOKE', snapshot_id, 0, 1,
            2, 'Late field', 'Late field', 'unmapped', 'UNMAPPED'
        );
        RAISE EXCEPTION 'Field was appended to a sealed snapshot';
    EXCEPTION WHEN OTHERS THEN
        IF position('child set is sealed' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO product_rows (
            project_id, input_snapshot_id, source_sheet_id,
            source_row_number, part_number, part_number_sha256,
            schema_sha256, input_snapshot, idempotency_key
        ) VALUES (
            'SNAPSHOT_SMOKE', snapshot_id, 0,
            3, 'LATE-001', repeat('0', 64), repeat('6', 64),
            '{"Part #":"LATE-001"}'::jsonb, repeat('a', 64)
        );
        RAISE EXCEPTION 'Row was appended to a sealed snapshot';
    EXCEPTION WHEN OTHERS THEN
        IF position('child set is sealed' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        UPDATE input_snapshots SET decision = 'REVIEW_REQUIRED' WHERE id = snapshot_id;
        RAISE EXCEPTION 'Input snapshot append-only guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        UPDATE project_fields SET raw_header = 'Changed' WHERE id = field_id;
        RAISE EXCEPTION 'Snapshot project field guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        DELETE FROM project_fields WHERE id = field_id;
        RAISE EXCEPTION 'Snapshot project field delete guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('append-only' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    INSERT INTO project_fields (
        project_id, sheet_id, header_row, column_index,
        raw_header, canonical_field, selection_mode, automation_mode
    ) VALUES (
        'SNAPSHOT_SMOKE', 0, 1, 99,
        'Legacy field', 'Legacy field', 'unmapped', 'UNMAPPED'
    ) RETURNING id INTO legacy_field_id;

    BEGIN
        UPDATE project_fields
        SET input_snapshot_id = snapshot_id
        WHERE id = legacy_field_id;
        RAISE EXCEPTION 'Legacy field was attached to an existing snapshot';
    EXCEPTION WHEN OTHERS THEN
        IF position('reference is immutable' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    DELETE FROM project_fields WHERE id = legacy_field_id;
    IF EXISTS (SELECT 1 FROM project_fields WHERE id = legacy_field_id) THEN
        RAISE EXCEPTION 'Legacy project field delete was unexpectedly suppressed';
    END IF;

    BEGIN
        DELETE FROM product_rows WHERE id = row_id;
        RAISE EXCEPTION 'Snapshot product row delete guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('cannot be deleted' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;

    BEGIN
        INSERT INTO product_rows (
            project_id, input_snapshot_id, source_sheet_id,
            source_row_number, part_number, part_number_sha256,
            schema_sha256, input_snapshot, idempotency_key
        ) VALUES (
            'SMOKE_TWO', snapshot_id, 0,
            3, 'WRONG-001', repeat('0', 64), repeat('6', 64),
            '{"Part #":"WRONG-001"}'::jsonb, repeat('9', 64)
        );
        RAISE EXCEPTION 'Cross-project snapshot guard did not fire';
    EXCEPTION WHEN OTHERS THEN
        IF position('belongs to another project' in SQLERRM) = 0 THEN
            RAISE;
        END IF;
    END;
END
$$;

ROLLBACK;

SELECT 'INPUT_SNAPSHOT_SMOKE_OK' AS result;
