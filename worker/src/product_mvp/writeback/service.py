"""Writeback orchestration on injected Sheets, source authority and durable store."""
from copy import deepcopy
from uuid import UUID
import re
from product_mvp.integrations.google.auth import GoogleWriteScopeMissing
from product_mvp.integrations.google.writeback_policy import (
    LEGACY, TEST_MVP, require_profile_scopes, validate_profile, validate_test_targets)
from product_mvp.writeback.plan import build_plan, digest, PlanError, task_write_coordinates
from product_mvp.writeback.precheck import read_grid, check, structure_matches
from product_mvp.writeback.apply import apply
from product_mvp.writeback.receipts import verify, receipts
from product_mvp.writeback.reconcile import outcome
from product_mvp.writeback.store import RequestConflict


FINAL_CURRENTNESS_REFUSALS = frozenset({
    'FINAL_VERSION_REQUIRED', 'FINAL_VERSION_SUPERSEDED',
    'FINAL_VERSION_CHANGED', 'UNRESOLVED_FINAL_GATES',
})


def rejection_status(error):
    status = getattr(error, 'status_code', None)
    if status is None: status = getattr(getattr(error, 'response', None), 'status_code', None)
    if status is None: status = getattr(getattr(error, 'resp', None), 'status', None)
    return status


def definitive_rejection(error):
    """Only conclusive request/auth/target rejections preclude a retry."""
    return rejection_status(error) in {400, 403, 404}


# A late batch of the abandoned attempt must have had time to land before the review.
CLOSE_MIN_AGE_SECONDS = 300


class WritebackError(RuntimeError):
    def __init__(self, status_code, code):
        self.status_code, self.code = status_code, code
        super().__init__(code)


class WritebackService:
    def __init__(self, *, allowed_targets, credentials, sheets, store, source_loader, profile=LEGACY):
        validate_profile(profile)
        self.profile = profile
        self._test_allowed_targets = validate_test_targets(allowed_targets) if profile == TEST_MVP else ()
        self.allowed_targets, self.credentials, self.sheets = allowed_targets, credentials, sheets
        self.store, self.source_loader = store, source_loader

    def require_access(self, spreadsheet_id):
        targets = self._test_allowed_targets if self.profile == TEST_MVP else self.allowed_targets
        if spreadsheet_id not in targets:
            raise WritebackError(403, 'WRITE_TARGET_NOT_ALLOWED')
        try:
            require_profile_scopes(self.credentials, self.profile)
        except GoogleWriteScopeMissing:
            raise WritebackError(412, 'WRITE_SCOPE_MISSING') from None

    def execute(self, project_id, request):
        return self._command(project_id, request, self._execute)

    def close_unresolved(self, project_id, request):
        """A person ends an unknown attempt after a fresh read. Nothing is sent."""
        return self._command(project_id, request, self._close_unresolved)

    def _command(self, project_id, request, action):
        self.require_access(request.get('spreadsheetId'))
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project_id)
                or type(request.get('sheetId')) is not int or request['sheetId'] < 0
                or not isinstance(request.get('finalVersionRef'), str)):
            raise WritebackError(422, 'INVALID_WRITEBACK_REQUEST')
        try:
            request = {**request, 'requestId': str(UUID(request['requestId']))}
        except (ValueError, TypeError, KeyError):
            raise WritebackError(422, 'INVALID_WRITEBACK_REQUEST') from None
        try:
            with self.store.session(project_id, request) as session:
                return action(session, project_id, request)
        except RequestConflict:
            raise WritebackError(409, 'WRITEBACK_REQUEST_REUSED') from None
        except PlanError as error:
            raise WritebackError(409, str(error)) from None

    def _read_grid(self, plan):
        if self.profile == TEST_MVP:
            self.require_access(plan['request']['spreadsheetId'])
        return read_grid(self.sheets, plan)

    def _apply(self, plan, sent):
        if self.profile == TEST_MVP:
            self.require_access(plan['request']['spreadsheetId'])
        return apply(self.sheets, plan, sent)

    def _load_send_source(self, project, final_ref):
        from product_mvp.export.local import ExportBlocked, retained_export_checks

        with retained_export_checks():
            try:
                return self.source_loader(project, final_ref)
            except ExportBlocked as error:
                raise PlanError('UNRESOLVED_FINAL_GATES') from error

    def _current(self, project, plan, *, send=True):
        loader = self._load_send_source if send else self.source_loader
        final, snapshot = loader(project, plan['request']['finalVersionRef'])
        if final.get('sourceToken') != plan['sourceToken'] or digest(snapshot) != plan['snapshotSha256']:
            raise WritebackError(409, 'FINAL_VERSION_CHANGED')

    def _result(self, session, plan, checked, status, *, written=0, changed=(), verified=(), not_written=(), send_intent=None, resolution=None):
        result = {'status': status, 'written': written, 'conflicts': checked['conflicts'],
            'blocked': checked['blocked'],
            'changedAfterWrite': [] if status == 'NOT_APPLIED' else checked['changedAfterWrite'] + list(changed),
            'notWritten': [{'row': c['row'], 'column': c['column'], 'planned': c['value']} for c in not_written],
            'receiptRef': plan['id']}
        if resolution:
            result['resolution'] = resolution
        if plan.get('leftEmptyRows'):
            result['leftEmptyRows'] = deepcopy(plan['leftEmptyRows'])
        if plan.get('emptySourceSummary'):
            result['emptySourceSummary'] = deepcopy(plan['emptySourceSummary'])
        if plan.get('selection'):result['selection']=deepcopy(plan['selection'])
        session.save(plan, status, check=checked, sent=send_intent, result=result, receipts=receipts(plan, verified))
        return result

    def _verified_result(self, session, project, plan, checked, sent, status):
        # The read-back is historical evidence even if the current FINAL changed
        # after the batch left the process. Commit it before checking currency.
        result = self._result(session, plan, checked, status, written=len(sent), verified=sent)
        self.require_access(plan['request']['spreadsheetId'])
        self._current(project, plan)
        return result

    @staticmethod
    def _saved_plan(existing, project, request):
        plan = existing.get('plan')
        if (not isinstance(plan, dict) or plan.get('request') != request or plan.get('projectId') != project
                or digest({k: v for k, v in plan.items() if k != 'id'}) != plan.get('id')):
            raise WritebackError(409, 'WRITEBACK_PLAN_INTEGRITY_FAILED')
        return plan

    def _close_unresolved(self, session, project, request):
        existing = session.existing()
        if existing is None:
            raise WritebackError(404, 'WRITEBACK_REQUEST_NOT_FOUND')
        plan = self._saved_plan(existing, project, request)
        if existing['status'] != 'UNKNOWN' and existing.get('result'):
            return existing['result']  # Ended already; this browser only lost the answer.
        if existing['status'] != 'UNKNOWN' or not existing.get('sent'):
            raise WritebackError(409, 'WRITEBACK_NOT_UNRESOLVED')
        age = session.age_seconds()
        if age is None or age < CLOSE_MIN_AGE_SECONDS:
            raise WritebackError(409, 'WRITEBACK_CLOSE_TOO_EARLY')
        try:
            grid = self._read_grid(plan)
        except Exception as error:
            # Only an answer that this sheet no longer exists counts as a changed structure.
            if str(error) != 'READ_SHEET_MISSING' and rejection_status(error) not in {400, 404}:
                raise
            grid = None
        checked, sent = existing['check'], existing['sent']
        resolution = {'action': 'CLOSED_AFTER_REVIEW', 'actorKind': 'HUMAN', 'structureChanged': False}
        if grid is None or not structure_matches(plan, grid):
            # Coordinates prove nothing now: no receipt, every sent cell stays unconfirmed.
            return self._result(session, plan, checked, 'PARTIAL_CONFLICTS', not_written=sent,
                                resolution={**resolution, 'structureChanged': True})
        state = outcome(sent, grid)
        if state == 'NOT_APPLIED':
            return self._result(session, plan, checked, 'NOT_APPLIED', not_written=sent, resolution=resolution)
        changed = verify(sent, grid)
        lost = {(c['row'], c['column']) for c in changed}
        # Google applies a batch as a whole. A cell still in its earlier state says that ours
        # never arrived, so an equal value elsewhere was typed by somebody else.
        untouched = state == 'UNKNOWN' and any(grid[(c['row'], c['columnIndex'])] == c['before'] for c in sent)
        verified = [] if untouched else [c for c in sent if (c['row'], c['column']) not in lost]
        return self._result(session, plan, checked, 'APPLIED' if state == 'APPLIED' else 'PARTIAL_CONFLICTS',
                            written=len(verified), changed=changed, verified=verified, resolution=resolution,
                            not_written=[c for c in sent if (c['row'], c['column']) not in lost] if untouched else ())

    def _execute(self, session, project, request):
        existing = session.existing()
        if existing:
            plan = self._saved_plan(existing, project, request)
        uncertain = existing is not None and existing['status'] == 'UNKNOWN'
        if existing and existing.get('result') is not None and not uncertain:
            if (existing['status'] in {'VERIFIED', 'APPLIED'} and existing.get('sent')
                    or any(key in plan for key in ('selection','mutationScope','noteScope','reportOnlyScope'))):
                self._current(project, plan, send=False)
            return existing['result']
        # A persisted plan with no send intent is still a potential first send.
        # Only an exact durable intent may enter reconciliation past this fence.
        if existing is None or not existing.get('sent'):
            session.pending()
        if existing:
            plan = existing['plan']
        else:
            final, snapshot = self._load_send_source(project, request['finalVersionRef'])
            # M01's snapshot carries exact pre-activation pins and mutation mask;
            # later receipts can never enlarge that task. Its own receipts only say
            # what this task already wrote into a cell it may write (ADR 0058).
            # Legacy keeps its established latest-receipt behavior.
            scoped = 'mutationScope' in snapshot or 'reportOnlyScope' in snapshot
            plan = build_plan(project, request, final, snapshot,
                {} if 'mutationScope' in snapshot else session.ownership(),
                session.task_receipts(snapshot['snapshotRef'], task_write_coordinates(snapshot)) if scoped else None)
            session.save(plan, 'PLANNED')
        # All local authority/DB/XLSX work precedes the final Sheets precheck.
        # After that read, only durable send-intent checkpoints precede apply.
        try:
            self._current(project, plan)
        except (WritebackError, PlanError) as error:
            code = error.code if isinstance(error, WritebackError) else str(error)
            if not (existing and existing.get('sent') and code in FINAL_CURRENTNESS_REFUSALS):
                raise
            # A stale FINAL cannot authorize a resend or new receipts. Keep
            # the durable intent unresolved for the same request (U4b339).
            return self._result(session, plan, existing['check'], 'UNKNOWN')
        try:
            grid = self._read_grid(plan)
        except Exception:
            if uncertain and existing.get('result') is not None:
                return existing['result']
            if uncertain and existing.get('sent'):
                return self._result(session, plan, existing['check'], 'UNKNOWN')
            raise
        if existing and existing.get('sent'):
            checked, sent = existing['check'], existing['sent']
            if not structure_matches(plan, grid):
                return self._result(session, plan, checked, 'UNKNOWN')
            state = outcome(sent, grid)
            if state == 'APPLIED':
                return self._verified_result(session, project, plan, checked, sent, 'APPLIED')
            if state == 'UNKNOWN':
                return self._result(session, plan, checked, 'UNKNOWN', changed=verify(sent, grid))
            # NOT_APPLIED permits only the exact saved send after another
            # complete precheck. Reconciliation alone is not a fresh precheck:
            # customer cells or structure can change between the two reads.
            try:
                self._current(project, plan)
            except (WritebackError, PlanError) as error:
                code = error.code if isinstance(error, WritebackError) else str(error)
                if code not in FINAL_CURRENTNESS_REFUSALS:
                    raise
                return self._result(session, plan, checked, 'UNKNOWN')
            try:
                grid = self._read_grid(plan)
            except Exception:
                return self._result(session, plan, checked, 'UNKNOWN')
            retry = check(plan, grid)
            if retry['blocked'] or retry['cells'] != sent:
                return self._result(session, plan, checked, 'UNKNOWN')
        checked = check(plan, grid)
        if checked['blocked']:
            return self._result(session, plan, checked, 'BLOCKED_STRUCTURE', send_intent=[])
        sent = checked['cells']
        if not sent:
            return self._result(session, plan, checked, 'PARTIAL_CONFLICTS' if checked['conflicts'] else 'VERIFIED', send_intent=[])
        # A resumed command gets at most one retry send in this invocation.
        max_attempts = 1 if existing and existing.get('sent') else 2
        for attempt in range(max_attempts):
            session.save(plan, 'UNKNOWN', check=checked, sent=sent)
            try:
                self._apply(plan, sent)
            except Exception as error:
                if definitive_rejection(error):
                    return self._result(session, plan, checked, 'NOT_APPLIED', not_written=sent)
                try:
                    grid = self._read_grid(plan)
                except Exception:
                    return self._result(session, plan, checked, 'UNKNOWN')
                if not structure_matches(plan, grid):
                    return self._result(session, plan, checked, 'UNKNOWN')
                state = outcome(sent, grid)
                if state == 'APPLIED':
                    return self._verified_result(session, project, plan, checked, sent, 'APPLIED')
                if state == 'NOT_APPLIED' and attempt + 1 < max_attempts:
                    try:
                        self._current(project, plan)
                    except (WritebackError, PlanError) as error:
                        code = error.code if isinstance(error, WritebackError) else str(error)
                        if code not in FINAL_CURRENTNESS_REFUSALS:
                            raise
                        return self._result(session, plan, checked, 'UNKNOWN')
                    try:
                        grid = self._read_grid(plan)
                    except Exception:
                        return self._result(session, plan, checked, 'UNKNOWN')
                    retry = check(plan, grid)
                    if retry['blocked'] or retry['cells'] != sent:
                        return self._result(session, plan, checked, 'UNKNOWN')
                    continue
                if state == 'NOT_APPLIED':
                    return self._result(session, plan, checked, 'NOT_APPLIED', not_written=sent)
                return self._result(session, plan, checked, 'UNKNOWN', changed=verify(sent, grid))
            try:
                grid = self._read_grid(plan)
            except Exception:
                return self._result(session, plan, checked, 'UNKNOWN')
            if not structure_matches(plan, grid):
                return self._result(session, plan, checked, 'UNKNOWN')
            changed = verify(sent, grid)
            if changed:
                if outcome(sent, grid) == 'NOT_APPLIED':
                    return self._result(session, plan, checked, 'NOT_APPLIED', not_written=sent)
                return self._result(session, plan, checked, 'UNKNOWN', changed=changed)
            return self._verified_result(session, project, plan, checked, sent, 'VERIFIED')
        raise AssertionError('unreachable')
