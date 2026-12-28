"""Draft metadata check. Authorization and material outcomes are separate."""

from product_mvp.collection.contracts import digest, sha256
from product_mvp.collection.robots import robots_response


_HTTP_STATUS_GAPS = [{"code": "HTTP_STATUS_REQUIRES_COORDINATOR_DECISION", "scope": "HTTP_STATUS"}]


def robots_policy_shape(work, capture, head):
    """Check the three exact records after lookup, without issuing a receipt."""
    if not all(isinstance(value, dict) for value in (work, capture, head)):
        return False
    definition = work.get("body")
    decision = head.get("decision")
    attempt = head.get("attempt")
    blob = capture.get("rawBlob")
    if not all(isinstance(value, dict) for value in (definition, decision, attempt, blob)):
        return False
    work_id = work.get("workId")
    capture_id = capture.get("responseId")
    status = capture.get("status")
    complete_policy_transport = (
        sha256(work_id)
        and capture.get("workId") == head.get("workId") == work_id
        and bool(capture_id)
        and head.get("lastCaptureId") == capture_id
        and definition.get("stage") == definition.get("materialClass") == "ROBOTS"
        and capture.get("intendedMaterialClass") == "ROBOTS"
        and work.get("state") == "SUCCEEDED"
        and work.get("reason") == "ROBOTS_NOT_PRESENT"
        and type(status) is int and status in (404, 410)
        and capture.get("bodyComplete") is True
        and capture.get("bodyAbsentReason") is None
        and capture.get("validationRequired") is False
        and capture.get("materialStatus") == "BODY_INCOMPLETE"
        and capture.get("gaps") == _HTTP_STATUS_GAPS
        and sha256(blob.get("sha256"))
        and type(blob.get("sizeBytes")) is int and blob["sizeBytes"] >= 0
    )
    if not complete_policy_transport:
        return False
    settled_policy_decision = (
        head.get("state") == decision.get("disposition") == "VERIFY_NEW_CAPTURE"
        and decision.get("format") == "M02_ACQUISITION_DECISION_V1"
        and decision.get("code") == "ROBOTS_NOT_PRESENT"
        and decision.get("responseRetained") is True
        and attempt.get("format") == "M02_ACQUISITION_ATTEMPT_V1"
        and sha256(attempt.get("attemptId"))
        and decision.get("attemptId") == attempt["attemptId"]
        and all(type(attempt.get(key)) is int and type(decision.get(key)) is int
                and decision[key] == attempt[key] for key in ("attemptOrdinal", "hopOrdinal"))
    )
    if not settled_policy_decision:
        return False
    policy = robots_response(status, b"", "", complete=True)
    return (policy.state, policy.reason) == ("NO_RULES", "ROBOTS_NOT_PRESENT")


def policy_only_robots_proof(work, capture, head, *, authority):
    """Bind the additional policy fact to the authority verified by the closure reader."""
    if (not isinstance(authority, dict)
            or authority.get("kind") not in {"HISTORICAL_READ_ARCHIVE", "RETAINED_PROCESSING"}
            or not sha256(authority.get("sha256"))
            or not robots_policy_shape(work, capture, head)
            or authority.get("captureSha256") != digest(capture)
            or authority.get("headSha256") != digest(head)):
        return None
    return {
        "kind": "POLICY_ONLY_ROBOTS",
        "workId": work["workId"],
        "captureId": capture["responseId"],
        "captureSha256": authority["captureSha256"],
        "authority": {"kind": authority["kind"], "sha256": authority["sha256"]},
    }
