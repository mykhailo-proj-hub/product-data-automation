"""Connection-bound M01 adapter. Never opens a second freshness transaction."""
from product_mvp.inputs.intake.workflow_store import PostgresWorkflowStore
from product_mvp.inputs.intake.workflow import WorkflowError
from .contracts import fail


class M01ProducerReader:
    def __init__(self):
        self.source = PostgresWorkflowStore('')

    def lock(self, connection, project_id):
        try:
            # SAVEPOINT preserves inspectable historical receipts even when the
            # shared guard row/table is missing. It never supplies READY.
            with connection.transaction():
                guard = self.source._guard(connection, lock=True)
        except WorkflowError as error:
            if error.code != 'RESTORE_AUTHORITY_UNAVAILABLE':
                raise
            guard = {'status': 'UNAVAILABLE', 'restoreGeneration': 'UNAVAILABLE'}
        head = self.source._head(connection, project_id, lock=True)
        return guard, head

    def resolve(self, connection, project_id, task_id, guard, head):
        # The owner-supplied public hook verifies required Comment receipts in
        # the same transaction; absent hook fails closed for admission.
        hook = getattr(self.source, 'resolve_prepared_locked', None)
        if hook is None:
            fail('M01_PRODUCER_READER_UNAVAILABLE', 'Verified M01 producer reader is unavailable.', 503)
        return hook(connection, project_id, task_id, guard=guard, head=head)
