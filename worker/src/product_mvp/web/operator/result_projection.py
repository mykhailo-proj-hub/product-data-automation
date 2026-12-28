"""The Result screen, built in the background for display only.

One answer holds what three slow reads show: readiness, the write plan and the
table with its export check. Saving, export and writing never read it.
"""
from product_mvp.operator.postgres import PostgresOperatorStore
from product_mvp.operator.table_projection_contract import UnprovableTableProjection


class OneReadStore(PostgresOperatorStore):
    """For the background worker: the table and the Result screen share one BASE per snapshot.

    BASE also reads files. The worker proves their bytes before and after every build.
    """
    def _envelope(self, connection, run_id, **options):
        from product_mvp.inputs.prepared import once_per_snapshot
        from product_mvp.operator.final_values import RELEASE
        if options.keys() - {'_plan_scope'} or RELEASE.fullmatch(run_id):
            return super()._envelope(connection, run_id, **options)
        return once_per_snapshot(connection, ('cabinet BASE', run_id),
                                 lambda: super(OneReadStore, self)._envelope(connection, run_id, **options))


def create_result_builder(settings_provider, store_provider):
    def build(connection, scope, report, check):
        from product_mvp.operator.collection_plan_reads import CompletionPlanReadScope
        from product_mvp.web.operator.read_models import export_result, read_bridge_parts, table_projection
        from product_mvp.web.operator.writeback import stored_target

        settings, store, plans = settings_provider(), store_provider(), {}
        with CompletionPlanReadScope() as plan_scope:
            parts = read_bridge_parts(connection, settings, store, scope.project_id, plan_scope=plan_scope,
                                      check_reader=check, _loaded=plans)
        parts.pop('asOf')
        target = stored_target(connection, settings, store, scope.project_id, scope.requested_runtime_id, plans)
        check()

        def load_plan(run_id):
            if isinstance(plans[run_id], Exception):
                raise plans[run_id]
            return plans[run_id]

        # The export check finds stale rows in its own FINAL plan.
        report = {key: value for key, value in report.items() if key != '_leftEmptyStaleResolvedRowIds'}
        result = export_result(report, settings, load_plan)
        if result['reason'] == 'EXPORT_CHECK_UNAVAILABLE':
            raise UnprovableTableProjection('RESULT_EXPORT_CHECK_UNAVAILABLE')
        return {'projectId': scope.project_id, 'runtimeRunId': scope.requested_runtime_id, 'parts': parts,
                'target': target, 'table': table_projection(report, result=result)}
    return build
