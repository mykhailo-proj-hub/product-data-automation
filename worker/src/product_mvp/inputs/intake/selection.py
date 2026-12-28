"""Explicit, immutable input selection over a captured M01 snapshot.

This ledger never changes a captured cell, approves a product, or activates an
input. The caller owns project/context binding, durable transactions and M02
handoff. All public payloads are detached JSON records.
"""
from __future__ import annotations

import collections
import functools
import hashlib
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .duplicates import RULES_VERSION

# Request-key prefix of the system's own full-match resolution (IN-AC40).
AUTO_FULL_MATCH_KEY = "auto-full-match:"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


class SelectionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> None:
    raise SelectionError(code, message)


@dataclass(frozen=True, slots=True)
class SelectionPreview:
    _json: str

    def to_payload(self) -> dict[str, Any]:
        return json.loads(self._json)


@dataclass(frozen=True, slots=True)
class SelectionReceipt:
    _json: str

    def to_payload(self) -> dict[str, Any]:
        return json.loads(self._json)


@functools.lru_cache(maxsize=2)
def _parsed(snapshot_json: str) -> Any:
    """Shared read-only parse of the stored projection.

    Each command replay re-read the full projection (1 013 parses, 47 of 60 s
    for five duplicate decisions on P025). Callers must not mutate the result.
    """
    return json.loads(snapshot_json)


_TEXTS = collections.OrderedDict()
_TEXTS_LOCK = threading.Lock()


def remember_immutable(projection: Mapping[str, Any]) -> None:
    """Register a projection that nobody mutates (the shared cross-request one)."""
    with _TEXTS_LOCK:
        if id(projection) not in _TEXTS or _TEXTS[id(projection)][0] is not projection:
            _TEXTS[id(projection)] = (projection, None)  # holding it keeps the id unique
        _TEXTS.move_to_end(id(projection))
        while len(_TEXTS) > 2:
            _TEXTS.popitem(last=False)


def _projection_text(snapshot: Mapping[str, Any]) -> str:
    """Canonical text; a registered immutable projection is encoded once."""
    with _TEXTS_LOCK:
        hit = _TEXTS.get(id(snapshot))
        if hit is None or hit[0] is not snapshot:
            hit = None
        elif hit[1] is not None:
            return hit[1]
    text = _json(snapshot)
    if hit is not None:
        with _TEXTS_LOCK:
            if _TEXTS.get(id(snapshot), (None,))[0] is snapshot:
                _TEXTS[id(snapshot)] = (snapshot, text)
    return text


@dataclass(frozen=True, slots=True)
class SelectionState:
    _snapshot_json: str
    rules_version: str
    version: int = 1
    _excluded: tuple[tuple[str, str], ...] = ()
    _decisions_json: tuple[str, ...] = ()
    _history_json: tuple[str, ...] = ()

    @classmethod
    def create(cls, snapshot: Mapping[str, Any], *, rules_version: str = RULES_VERSION) -> SelectionState:
        # Canonical JSON re-encodes a parsed copy to the same text, so the
        # stored text is the first encoding; the parse is the shared one.
        text = _projection_text(snapshot)
        copied = _parsed(text)
        if not isinstance(rules_version, str) or not rules_version:
            _fail("INVALID_RULES", "Comparison rules must be specified")
        if not copied.get("snapshotId") or not isinstance(copied.get("rows"), list):
            _fail("INVALID_SNAPSHOT", "A captured input snapshot is required")
        rows = copied["rows"]
        ids = [row.get("rowId") for row in rows]
        numbers = [row.get("sourceRow") for row in rows]
        if (len(rows) > 2000 or any(not isinstance(identity, str) or not identity for identity in ids)
                or len(set(ids)) != len(ids) or len(set(numbers)) != len(numbers)):
            _fail("INVALID_SNAPSHOT", "Distinct physical rows within M01 capacity are required")
        for group in copied.get("duplicates", []):
            members = group.get("rowIds", [])
            if (group.get("ruleVersion") != rules_version or not group.get("fingerprint")
                    or len(members) < 2 or len(set(members)) != len(members)
                    or not set(members) <= set(ids)
                    or {row.get("sourceId") for row in group.get("rows", [])} != set(members)):
                _fail("INVALID_SNAPSHOT", "Duplicate groups must bind the captured rows and rules")
        return cls(text, rules_version)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, snapshot: Mapping[str, Any]) -> SelectionState:
        """Reconstruct trusted persistence by replay, never by accepting kept IDs.

        The raw snapshot must come from the caller's immutable snapshot store.
        A digest is an integrity check, not authentication of an external record.
        """
        supplied = json.loads(_json(payload))
        state = cls.create(snapshot, rules_version=supplied.get("rulesVersion", ""))
        for record in supplied.get("history", []):
            state, receipt = state._apply(record["command"], reused_from=record["receipt"].get("reusedFrom"))
            if receipt.to_payload() != record["receipt"]:
                _fail("INVALID_LEDGER", "Selection receipt does not match command replay")
        if state.to_payload() != supplied:
            _fail("INVALID_LEDGER", "Selection state does not match command replay")
        return state

    @property
    def snapshot_id(self) -> str:
        return _parsed(self._snapshot_json)["snapshotId"]

    def _view(self, excluded: Mapping[str, str], decisions: list[dict[str, Any]]) -> dict[str, Any]:
        snapshot = _parsed(self._snapshot_json)
        order = [row["rowId"] for row in snapshot["rows"]]
        kept = [identity for identity in order if identity not in excluded]
        kept_set = set(kept)
        unresolved = []
        for group in snapshot.get("duplicates", []):
            members = [row for row in group["rows"] if row["sourceId"] in kept_set]
            resolutions = [(set(item["scopeRowIds"]), item["action"]) for item in decisions
                           if item.get("groupFingerprint") == group["fingerprint"]]
            pending_ids: set[str] = set()
            pending_exact_ids: set[str] = set()
            pending_count = 0
            member_ids = {row["sourceId"] for row in members}
            if not resolutions:
                pending_count = len(members) * (len(members) - 1) // 2
                pending_ids = member_ids if pending_count else set()
                pending_exact_ids = {identity for subgroup in group.get("exactSubgroups", [])
                                     if len(set(subgroup["rowIds"]) & member_ids) > 1
                                     for identity in subgroup["rowIds"] if identity in member_ids}
            elif not any(action != "KEEP_ORIGINALS" and member_ids <= scope for scope, action in resolutions):
                for offset, left in enumerate(members):
                    for right in members[offset + 1:]:
                        exact = left["partText"] == right["partText"]
                        resolved = any(left["sourceId"] in scope and right["sourceId"] in scope
                                       and (action != "KEEP_ORIGINALS" or not exact)
                                       for scope, action in resolutions)
                        if not resolved:
                            pending_count += 1
                            pending_ids.update((left["sourceId"], right["sourceId"]))
                            if exact:
                                pending_exact_ids.update((left["sourceId"], right["sourceId"]))
            if pending_count:
                unresolved.append({"groupFingerprint": group["fingerprint"], "kind": group["kind"],
                                   "rowIds": [identity for identity in group["rowIds"] if identity in pending_ids],
                                   "unresolvedRelations": pending_count,
                                   "exactSubgroups": [{**subgroup, "rowIds": [identity for identity in subgroup["rowIds"]
                                                                             if identity in pending_exact_ids]}
                                                      for subgroup in group.get("exactSubgroups", [])
                                                      if len(set(subgroup["rowIds"]) & pending_exact_ids) > 1]})
        row_blockers = [item for item in snapshot.get("issues", [])
                        if item.get("severity") == "ROW_BLOCKER" and item.get("rowId") in kept_set]
        structural = [item for item in snapshot.get("issues", []) if item.get("severity") == "BLOCKER"]
        structural_ready = snapshot.get("structuralReady") is True and not structural
        return {"keptRowIds": kept, "excludedRowIds": [identity for identity in order if identity in excluded],
                "exclusionReasons": dict(excluded), "unresolvedGroups": unresolved,
                "rowBlockers": row_blockers, "structuralBlockers": structural,
                "structuralReady": structural_ready,
                "inputSelectionReady": structural_ready and bool(kept) and not row_blockers and not unresolved}

    def to_payload(self) -> dict[str, Any]:
        view = self._view(dict(self._excluded), [json.loads(item) for item in self._decisions_json])
        payload = {"format": "M01_SELECTION_V1", "snapshotId": self.snapshot_id,
                   "rulesVersion": self.rules_version, "selectionVersion": self.version,
                   **view, "decisions": [json.loads(item) for item in self._decisions_json],
                   "history": [json.loads(item) for item in self._history_json]}
        return {**payload, "selectionDigest": _sha(payload)}

    def _prepare(self, raw: Mapping[str, Any], *, automatic_origin=None) -> tuple[dict[str, Any], dict[str, str], list[dict[str, Any]], SelectionReceipt | None]:
        command = json.loads(_json(raw))
        if not isinstance(command, dict):
            _fail("INVALID_COMMAND", "A single selection command is required")
        allowed = {"action", "scopeRowIds", "keepRowIds", "expectedSelectionVersion", "expectedSnapshotId",
                   "expectedRulesVersion", "groupFingerprint", "requestKey", "reason"}
        if set(command) - allowed:
            _fail("INVALID_COMMAND", "Unknown or conflicting selection command fields")
        key = command.get("requestKey")
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            _fail("INVALID_REQUEST_KEY", "A nonempty bounded request key is required")
        digest = _sha(command)
        for encoded in self._history_json:
            previous = json.loads(encoded)
            if previous["command"]["requestKey"] == key:
                if previous["receipt"]["commandDigest"] != digest:
                    _fail("REQUEST_KEY_CONFLICT", "Request key is already bound to another command")
                return command, dict(self._excluded), [], SelectionReceipt(_json(previous["receipt"]))
        if (type(command.get("expectedSelectionVersion")) is not int
                or command["expectedSelectionVersion"] != self.version
                or command.get("expectedSnapshotId") != self.snapshot_id
                or command.get("expectedRulesVersion") != self.rules_version):
            _fail("STALE_SELECTION", "Selection, snapshot or comparison rules changed; preview again")
        action = command.get("action")
        if not isinstance(action, str) or action not in {"KEEP_SELECTED", "KEEP_ALL_VARIANTS", "KEEP_ORIGINALS", "INPUT_EXCLUDE"}:
            _fail("INVALID_ACTION", "Exactly one supported selection action is required")
        scope = command.get("scopeRowIds")
        if (not isinstance(scope, list) or not scope or any(not isinstance(item, str) for item in scope)
                or len(set(scope)) != len(scope)):
            _fail("INVALID_SCOPE", "Specify distinct row identities in the action scope")
        snapshot = _parsed(self._snapshot_json)
        row_ids = {row["rowId"] for row in snapshot["rows"]}
        if not set(scope) <= row_ids:
            _fail("UNKNOWN_ROW", "Action scope contains an unknown row")
        excluded = dict(self._excluded)
        if set(scope) & excluded.keys():
            _fail("UNSELECTED_ROW", "Action scope contains an already excluded row")
        decisions = [json.loads(item) for item in self._decisions_json]
        if action == "INPUT_EXCLUDE":
            reason = command.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                _fail("REASON_REQUIRED", "Explicit input exclusion requires an operator reason")
            if "keepRowIds" in command or command.get("groupFingerprint") is not None:
                _fail("CONFLICTING_ACTION", "Input exclusion cannot include duplicate retention fields")
            excluded.update({identity: reason for identity in scope})
        else:
            group = next((item for item in snapshot.get("duplicates", [])
                          if item["fingerprint"] == command.get("groupFingerprint")), None)
            if group is None:
                _fail("STALE_GROUP", "The duplicate group fingerprint is unknown or changed")
            if len(scope) < 2 or not set(scope) <= set(group["rowIds"]):
                _fail("INVALID_SCOPE", "Duplicate actions require at least two rows from one bound group")
            if action == "KEEP_SELECTED":
                keep = command.get("keepRowIds")
                if (not isinstance(keep, list) or not keep or any(not isinstance(item, str) for item in keep)
                        or len(set(keep)) != len(keep) or not set(keep) <= set(scope)):
                    _fail("INVALID_KEEP", "Specify nonempty distinct rows to keep within the explicit scope")
                reason = ("duplicate_full_match" if automatic_origin is not None
                          else "duplicate_not_selected")
                excluded.update({identity: reason for identity in scope if identity not in keep})
            elif "keepRowIds" in command:
                _fail("CONFLICTING_ACTION", "Only KEEP_SELECTED accepts a keep list")
            if action == "KEEP_ORIGINALS":
                parts = {row["partText"] for row in group["rows"] if row["sourceId"] in scope}
                if len(parts) < 2:
                    _fail("EXACT_REPEAT_UNRESOLVED", "Keeping original spellings does not resolve an exact repeat")
            decisions.append({"action": action, "scopeRowIds": scope,
                              "groupFingerprint": group["fingerprint"]})
        before = self._view(dict(self._excluded), [json.loads(item) for item in self._decisions_json])
        after = self._view(excluded, decisions)
        if before == after:
            _fail("NO_CHANGE", "This action does not change selection or resolve a remaining relation")
        return command, excluded, decisions, None

    def preview(self, command: Mapping[str, Any]) -> SelectionPreview:
        self._public_command(command)
        prepared, excluded, decisions, replay = self._prepare(command)
        view = self.to_payload() if replay else self._view(excluded, decisions)
        return SelectionPreview(_json({"snapshotId": self.snapshot_id,
                                       "selectionVersion": self.version, "commandDigest": _sha(prepared),
                                       "action": prepared["action"], "scopeRowIds": prepared["scopeRowIds"],
                                       "replay": replay is not None,
                                       **{key: view[key] for key in ("keptRowIds", "excludedRowIds", "exclusionReasons",
                                                                    "unresolvedGroups", "rowBlockers", "structuralBlockers",
                                                                    "structuralReady", "inputSelectionReady")}}))

    def apply(self, command: Mapping[str, Any]) -> tuple[SelectionState, SelectionReceipt]:
        self._public_command(command)
        return self._apply(command)

    def _public_command(self, command: Mapping[str, Any]) -> None:
        key = command.get('requestKey') if isinstance(command, Mapping) else None
        if (isinstance(key,str) and key.startswith(AUTO_FULL_MATCH_KEY)
                and not any(json.loads(record)['command']['requestKey']==key for record in self._history_json)):
            _fail('RESERVED_REQUEST_KEY','Automatic full-match keys belong to the server.')

    def _apply(self, command: Mapping[str, Any], *,
               reused_from: Mapping[str, Any] | None = None) -> tuple[SelectionState, SelectionReceipt]:
        origin = _full_match_origin(command, _parsed(self._snapshot_json), reused_from)
        prepared, excluded, decisions, replay = self._prepare(command, automatic_origin=origin)
        if replay:
            return self, replay
        result_content = {"snapshotId": self.snapshot_id, "rulesVersion": self.rules_version,
                          "selectionVersion": self.version + 1, **self._view(excluded, decisions),
                          "decisions": decisions}
        receipt_body = {"requestKey": prepared["requestKey"], "commandDigest": _sha(prepared),
                        "snapshotId": self.snapshot_id, "rulesVersion": self.rules_version,
                        "previousSelectionVersion": self.version, "selectionVersion": self.version + 1,
                        "previousSelectionDigest": self.to_payload()["selectionDigest"],
                        "resultContentDigest": _sha(result_content)}
        if reused_from is not None:
            receipt_body["reusedFrom"] = json.loads(_json(reused_from))
        receipt = SelectionReceipt(_json({**receipt_body, "receiptDigest": _sha(receipt_body)}))
        record = _json({"command": prepared, "receipt": receipt.to_payload()})
        state = SelectionState(self._snapshot_json, self.rules_version, self.version + 1,
                               tuple(sorted(excluded.items())), tuple(_json(item) for item in decisions),
                               (*self._history_json, record))
        return state, receipt


def full_match_clusters(group: Mapping[str, Any]) -> list[list[str]]:
    """Rows of one group with the same Part # text and identical captured cells.

    A group's ``differences`` lists every column whose content differs between
    any members, so two rows are a full match when they agree on all of them.
    Clusters keep table order; the first row is the one that stays.
    """
    clusters: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for row in group["rows"]:
        identity = row["sourceId"]
        # Compare cell content only; a cell payload also carries its row number.
        values = tuple(_json(value["cell"]["cell"] if value["cell"] else None)
                       for difference in group.get("differences", [])
                       for value in difference["values"] if value["sourceId"] == identity)
        clusters.setdefault((row["partText"], values), []).append(identity)
    return [members for members in clusters.values() if len(members) > 1]


def _full_match_origin(command, snapshot, reused_from=None):
    """Validate server-only flat lineage against the current immutable case.

    Trusted persistence is replayed by from_payload; public commands cannot
    supply receipt metadata or mint the reserved automation key namespace.
    Old reuse receipts without this evidence retain their operator projection.
    """
    if not isinstance(command, Mapping):
        return None  # The ordinary command validator supplies INVALID_COMMAND.
    origin = (reused_from or {}).get('automaticFullMatchOrigin')
    if origin is None:
        if not str(command.get('requestKey','')).startswith(AUTO_FULL_MATCH_KEY):
            return None
        origin = {'command':command,'commandDigest':_sha(command)}
    if (not isinstance(origin,dict) or set(origin)!={'command','commandDigest'}
            or not isinstance(origin['command'],dict) or _sha(origin['command'])!=origin['commandDigest']):
        _fail('INVALID_AUTOMATION_LINEAGE','Automatic selection origin failed integrity.')
    original=origin['command']
    group=next((g for g in snapshot.get('duplicates',[]) if g['fingerprint']==command.get('groupFingerprint')),None)
    cluster=next((rows for rows in full_match_clusters(group) if rows==command.get('scopeRowIds')),None) if group else None
    if (set(original)!={'action','scopeRowIds','keepRowIds','groupFingerprint','expectedSelectionVersion',
                       'expectedSnapshotId','expectedRulesVersion','requestKey'}
            or type(original.get('expectedSelectionVersion')) is not int or original['expectedSelectionVersion']<1
            or not isinstance(original.get('expectedSnapshotId'),str) or not original['expectedSnapshotId']
            or not cluster or command.get('action')!='KEEP_SELECTED' or command.get('keepRowIds')!=cluster[:1]
            or original.get('action')!='KEEP_SELECTED' or original.get('scopeRowIds')!=cluster
            or original.get('keepRowIds')!=cluster[:1] or original.get('groupFingerprint')!=group['fingerprint']
            or original.get('expectedRulesVersion')!=group['ruleVersion']
            or original.get('requestKey')!=AUTO_FULL_MATCH_KEY+_sha({'group':group['fingerprint'],'rows':cluster})):
        _fail('INVALID_AUTOMATION_LINEAGE','Automatic selection requires the unchanged canonical full-match cluster.')
    return json.loads(_json(origin))


def resolve_full_matches(state: SelectionState) -> SelectionState:
    """Owner decision 01.11.2026 (M01 §4.1, IN-AC40): a full match needs no question.

    Fully identical rows keep the first one; the rest are excluded with reason
    ``duplicate_full_match`` through an ordinary recorded KEEP_SELECTED command.
    Rows that differ in any cell stay with the operator.
    """
    for group in _parsed(state._snapshot_json).get("duplicates", []):
        for cluster in full_match_clusters(group):
            key = AUTO_FULL_MATCH_KEY + _sha({"group": group["fingerprint"], "rows": cluster})
            if any(json.loads(record)["command"]["requestKey"] == key for record in state._history_json):
                continue
            command = {"action": "KEEP_SELECTED", "scopeRowIds": cluster, "keepRowIds": [cluster[0]],
                       "groupFingerprint": group["fingerprint"], "expectedSelectionVersion": state.version,
                       "expectedSnapshotId": state.snapshot_id, "expectedRulesVersion": state.rules_version,
                       "requestKey": key}
            try:
                state, _ = state._apply(command)
            except SelectionError as error:
                if error.code not in {"NO_CHANGE", "UNSELECTED_ROW"}:
                    raise
    return state


def preview_selection(state: SelectionState, command: Mapping[str, Any]) -> SelectionPreview:
    return state.preview(command)


def apply_selection(state: SelectionState, command: Mapping[str, Any]) -> tuple[SelectionState, SelectionReceipt]:
    return state.apply(command)


def reuse_selection(previous: SelectionState, snapshot: Mapping[str, Any], *,
                    rules_version: str = RULES_VERSION, verified_comparison=None) -> SelectionState:
    """Rebind only unchanged cases; changed cases return to explicit review.

    Raw content is compared in full. Verified own-marker projections can be
    added at this boundary later; arbitrary Comment text is never ignored.
    Original history remains on ``previous``; new receipts bind its snapshot,
    version, state digest and originating command with a deterministic key.
    """
    state = SelectionState.create(snapshot, rules_version=rules_version)
    old = _parsed(previous._snapshot_json)
    new = _parsed(state._snapshot_json)

    def basis(capture: dict[str, Any]) -> Any:
        source = capture.get("source", {})
        return {"source": {key: source.get(key) for key in ("spreadsheetId", "sheetId", "headerRow")},
                "columns": [{key: value for key, value in column.items() if key != "columnId"}
                            for column in capture.get("columns", [])]}

    if previous.rules_version != rules_version or basis(old) != basis(new):
        return state
    old_rows = {row["rowId"]: row for row in old["rows"]}
    new_rows = {row["rowId"]: row for row in new["rows"]}
    old_groups = {group["fingerprint"]: group for group in old.get("duplicates", [])}
    new_groups = {group["fingerprint"]: group for group in new.get("duplicates", [])}
    if verified_comparison is not None:
        from .marks import VerifiedComparison
        if not isinstance(verified_comparison, VerifiedComparison):
            _fail('UNTRUSTED_PROJECTION', 'Comparison evidence must come from the server ledger')
        evidence = verified_comparison.to_payload()
        if evidence['oldSnapshotId'] != old['snapshotId'] or evidence['newSnapshotId'] != new['snapshotId']:
            _fail('STALE_PROJECTION', 'Comparison evidence binds another source')
        old_rows = {row['rowId']: row for row in evidence['oldRows']}
        new_rows = {row['rowId']: row for row in evidence['newRows']}
        old_groups = {group['fingerprint']: group for group in evidence['oldGroups']}
        new_groups = {group['fingerprint']: group for group in evidence['newGroups']}
    for encoded in previous._history_json:
        record = json.loads(encoded)
        command = record["command"]
        scope = command["scopeRowIds"]
        if any(identity not in new_rows or new_rows[identity] != old_rows[identity] for identity in scope):
            continue
        fingerprint = command.get("groupFingerprint")
        if fingerprint and (fingerprint not in new_groups or new_groups[fingerprint] != old_groups.get(fingerprint)):
            continue
        # An input exclusion also binds surrounding membership: acquiring a new
        # duplicate relation requires review instead of silently reusing it.
        if not fingerprint:
            def memberships(groups: dict[str, Any]) -> list[str]:
                return sorted(key for key, group in groups.items() if set(scope) & set(group["rowIds"]))
            if memberships(old_groups) != memberships(new_groups):
                continue
        rebound = {**command, "expectedSnapshotId": state.snapshot_id,
                   "expectedSelectionVersion": state.version, "expectedRulesVersion": rules_version,
                   "requestKey": "reuse:" + _sha({"snapshotId": previous.snapshot_id,
                                                   "commandDigest": record["receipt"]["commandDigest"]})}
        try:
            provenance = {
                "snapshotId": previous.snapshot_id, "selectionVersion": previous.version,
                "selectionDigest": previous.to_payload()["selectionDigest"],
                "requestKey": command["requestKey"], "commandDigest": record["receipt"]["commandDigest"]}
            origin = _full_match_origin(command, old, record['receipt'].get('reusedFrom'))
            if origin is not None:
                provenance['automaticFullMatchOrigin']=origin
            state, _ = state._apply(rebound, reused_from=provenance)
        except SelectionError as error:
            if error.code not in {"NO_CHANGE", "UNSELECTED_ROW"}:
                raise
    return state
