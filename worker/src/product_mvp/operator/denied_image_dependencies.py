"""Metadata-only, retained FIELD_EMPTY proofs for denied IMAGE dependencies."""

from collections import defaultdict
from product_mvp.collection import sources
from product_mvp.collection.contracts import CollectionError, digest, sha256
from product_mvp.collection.discovery import official_candidate
from product_mvp.collection.http_transport import TransportError, validate_url
from product_mvp.collection.preflight_denial import KIND, verified_denial


def robots_parents(body):
    return set(body.get("parents", ())) | {
        edge["ref"]["workId"] for edge in body.get("dependencyRefs", ())
        if edge.get("kind") == "ROBOTS" and edge.get("ref", {}).get("workId")
    }


def denied_work(request, item, events):
    if len(events) != 1 or events[0]["kind"] != KIND:
        return None
    event, = events
    proof = {"body": event["body"], "ref": {
        "kind": "SOURCE_ACCESS_DENIAL", "eventId": event["eventId"], "sha256": digest(event["body"])
    }}
    return verified_denial(request, {**item, "preflightDenial": proof})


def _same_foreign_origin(robots, image, domains, source_snapshot, manufacturer):
    left = sources.exact_origin(robots["origin"])
    right = sources.exact_origin(image["origin"])
    if left != right:
        return False
    validate_url(left)
    if official_candidate(left, domains):
        return False
    records = source_snapshot.decisions.get((manufacturer, left), ())
    return sources.resolve_source_roles(records)["status"] == "SOURCE_ROLE_UNCONFIRMED"


def _historical_parents(connection, params):
    for sql, record_key in (
        ("""SELECT work_id,body,body_sha256 FROM m02_http_dispatches
            WHERE project_id=%s AND request_id=%s AND request_version=%s""", "acquisitionTarget"),
        ("""SELECT work_id,body,body_sha256 FROM m02_acquisition_events
            WHERE project_id=%s AND request_id=%s AND request_version=%s""", "target"),
    ):
        for work_id, body, checksum in connection.execute(sql, params):
            if digest(body) != checksum:
                raise ValueError("RETAINED_DENIED_DEPENDENCY_HISTORY_INVALID")
            yield work_id, robots_parents(body.get(record_key) or {})


def denied_image_dependencies(connection, project, request, plan_ref, work, bindings, events, *, lineage):
    """Issue only row-bound proofs from a checked successor and its sealed graph."""
    from product_mvp.collection.production_store import ProductionCollectionStore

    if not sha256(lineage):
        return {}
    params = (project, request["requestId"], request["requestVersion"])
    private = connection.execute("""SELECT body,body_sha256 FROM m02_http_private_inputs
        WHERE project_id=%s AND request_id=%s AND request_version=%s""", params).fetchone()
    if not private or digest(private[0]) != private[1] or private[1] != request["privateInputRef"]["sha256"]:
        return {}
    policy = private[0]["sourcePolicy"]
    domains = policy.get("officialDomains")
    if (digest(policy) != request["sourcePolicy"]["sha256"] or not isinstance(domains, list)
            or not domains or not all(isinstance(domain, str) and domain for domain in domains)):
        return {}
    source_snapshot = sources.CurrentSourceSnapshot((), sources._current(connection, project, "source"))

    refs = {entry["workId"]: entry for entry in work}
    if len(refs) != len(work):
        return {}
    children = defaultdict(set)
    rows = defaultdict(set)
    by_work = defaultdict(list)
    for item in work:
        for parent in robots_parents(item["body"]):
            children[parent].add(item["workId"])
    for item in bindings:
        rows[item["workId"]].add(item["rowId"])
    for event in events:
        by_work[event["workId"]].append(event)
    candidates = []
    for image in work:
        body = image["body"]
        parents = body.get("parents")
        if (body.get("materialClass") != "IMAGE" or body.get("genericAcquisition") is not True
                or image["reason"] != KIND or not isinstance(parents, list) or len(parents) != 1):
            continue
        robot_id, = parents
        robots = refs.get(robot_id)
        image_id = image["workId"]
        if (not robots or robots_parents(body) != {robot_id} or children[robot_id] != {image_id}
                or not rows[image_id] or rows[robot_id] != rows[image_id]):
            continue
        robot_body = robots["body"]
        if robot_body.get("stage") != "ROBOTS" or robot_body.get("materialClass") != "ROBOTS":
            continue
        try:
            if not _same_foreign_origin(robot_body, body, domains, source_snapshot, request["manufacturer"]):
                continue
            image_denial = denied_work(request, image, by_work[image_id])
            robot_denial = denied_work(request, robots, by_work[robot_id])
        except (CollectionError, TransportError):
            continue
        if not image_denial or not robot_denial:
            continue
        if any(ProductionCollectionStore._preflight_history(connection, project, request, work_id)
               for work_id in (image_id, robot_id)):
            continue
        candidates.append((image_id, robot_id, image_denial, robot_denial))

    if not candidates:
        return {}
    for work_id, parents in _historical_parents(connection, params):
        for parent in parents:
            children[parent].add(work_id)
    result = defaultdict(list)
    for image_id, robot_id, image_denial, robot_denial in candidates:
        if children[robot_id] != {image_id}:
            continue
        for row_id in sorted(rows[image_id]):
            proof = {
                "kind": "DENIED_NON_TEXT_DEPENDENCY", "rowId": row_id,
                "imageWorkId": image_id, "robotsWorkId": robot_id, "lineageSha256": lineage,
                "planSha256": plan_ref["sha256"], "imageDenialSha256": image_denial["ref"]["sha256"],
                "robotsDenialSha256": robot_denial["ref"]["sha256"],
            }
            result[row_id].append({"body": proof, "sha256": digest(proof)})
    return dict(result)
