BEGIN;
-- Match the bounded pending-discovery anti-join without scanning revoked history.
CREATE INDEX m02_work_events_discovery_revoked_capture
 ON m02_work_events(project_id,request_id,request_version,work_id,(body->>'captureId'))
 WHERE kind='DISCOVERY_SOURCE_UNRESOLVED'
 AND body->>'reasonCode'='SOURCE_ACCESS_REVOKED';
INSERT INTO schema_versions(version,description)
 VALUES(32,'M02 exact revoked-capture lookup for bounded discovery selection');
COMMIT;
