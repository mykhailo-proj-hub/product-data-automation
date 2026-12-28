"""Same-origin editorial policy API, separate from source approvals/launching."""
from pathlib import Path
from typing import Callable
import psycopg

from fastapi import APIRouter, Depends, Cookie, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from product_mvp.operator.store import OperatorConflictError, OperatorStoreError
from product_mvp.inputs.context_resolver import resolve_project_context, ContextResolutionError
from product_mvp.operator.text_brand_rules import (TextBrandRulesStore, SAFE_ID, FIXED_GUARDS,
    EXCEPTIONS, discover_candidates)
from product_mvp.fields.text.preparation import policy_sha256


class TextBrandRulesRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    expected_revision: int = Field(ge=0)
    expected_context_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    idempotency_key: str = Field(pattern=r'^[A-Za-z0-9_-]{1,96}$')
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2000)
    aliases: list[str] = Field(max_length=100)
    additional_guarded_names: list[str] = Field(max_length=100)


def approved_context(settings, project_id):
    if not SAFE_ID.fullmatch(project_id):
        raise OperatorStoreError('Invalid project identifier')
    try:
        with psycopg.connect(settings.database_url.get_secret_value()) as connection:
            return resolve_project_context(connection, settings, project_id)
    except ContextResolutionError:
        raise
    except Exception:
        raise ContextResolutionError('COLLECTION_MODE_UNAVAILABLE') from None


def create_operator_text_brand_rules_router(settings_provider: Callable, store_provider: Callable, *, security):
    router = APIRouter()

    @router.get('/v1/operator/text-brand-projects', dependencies=[Depends(security.require_read)])
    def projects():
        settings = settings_provider()
        root = Path(settings.project_config_root)
        if not root.is_dir() or root.is_symlink():
            raise HTTPException(503, 'Approved project configuration unavailable')
        result = []
        for path in sorted(root.glob('*.json'), key=lambda p: p.name)[:500]:
            if not SAFE_ID.fullmatch(path.stem):
                continue
            try:
                context = approved_context(settings, path.stem)
            except ContextResolutionError as exc:
                raise HTTPException(exc.status, exc.payload()) from None
            except (OSError, ValueError, OperatorStoreError):
                continue
            result.append({'projectId': path.stem, 'manufacturer': context.payload.identity.manufacturer,
                           'contextSha256': context.approval.context_sha256})
        return result

    @router.get('/v1/operator/projects/{project_id}/text-brand-rules', dependencies=[Depends(security.require_read)])
    def read(project_id: str, run_id: str | None = Query(default=None, max_length=160)):
        try:
            settings = settings_provider()
            context = approved_context(settings, project_id)
            journal = TextBrandRulesStore(settings.storage_root)
            active = journal.load(project_id, context.approval.context_sha256)
            if active['policySha256'] is None:
                active['policySha256'] = policy_sha256(project_id, active)
            source = store_provider()
            def reports():
                if run_id is not None:
                    report = source.read_run(run_id)
                    if report.get('projectId') != project_id:
                        raise OperatorStoreError('Discovery run belongs to another project')
                    yield report
                    return
                # Only operator runtime reports. Never scan training/blind files.
                runs = [r for r in source.list_runs() if r.get('projectId') == project_id
                        and r.get('reportKind') != 'FINAL_REVIEW' and '-release-' not in r.get('runId', '')]
                for summary in runs[:41]:
                    report = source.read_run(summary['runId'])
                    if report.get('projectId') != project_id:
                        raise OperatorStoreError('Discovery project mismatch')
                    yield report
            candidates, coverage = discover_candidates(context.payload.identity.manufacturer, reports())
            return {'projectId': project_id, 'contextSha256': context.approval.context_sha256,
                    'active': active, 'fixedGuards': list(FIXED_GUARDS), 'exceptions': list(EXCEPTIONS),
                    'candidates': candidates, 'coverage': coverage, 'history': journal.history(project_id)}
        except ContextResolutionError as exc:
            raise HTTPException(exc.status, exc.payload()) from None
        except OperatorStoreError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(503, 'Approved context or branding state unavailable; no fallback') from None
        except Exception:
            raise HTTPException(503, 'Local source discovery unavailable; no rules activated') from None

    @router.post('/v1/operator/projects/{project_id}/text-brand-rules')
    def save(project_id: str, request: TextBrandRulesRequest,
             product_mvp_operator_session: str | None = Cookie(default=None, alias='product_mvp_operator_session'),
             x_csrf_token: str | None = Header(default=None)):
        security.validate(product_mvp_operator_session, x_csrf_token)
        try:
            settings = settings_provider()
            context = approved_context(settings, project_id)
            result = TextBrandRulesStore(settings.storage_root).save(project_id,
                current_context_sha256=context.approval.context_sha256, **request.model_dump())
            # Recheck context after persistence: a concurrent context replacement
            # leaves a stale, inactive revision; never reports a current activation.
            if approved_context(settings, project_id).approval.context_sha256 != context.approval.context_sha256:
                raise OperatorConflictError('Context changed during confirmation; saved policy is stale')
            return result
        except ContextResolutionError as exc:
            raise HTTPException(exc.status, exc.payload()) from None
        except OperatorConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except OperatorStoreError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception:
            raise HTTPException(503, 'Branding confirmation unavailable; retry the same request key') from None

    return router
