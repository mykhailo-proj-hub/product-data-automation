import { partQuery, sameSelection, type PartSelection } from './bridgeParts';
import { ApiError, type OperatorApi } from '../api';
import { isPhotoAction } from './types';
import type { ActionInput, CellDetail, LeaveEmptyInput, LeaveEmptyResult, NotFoundInput, NotFoundResult, ReviewSource, TablePage, TableQuery } from './types';

// Server read models (contracts/read-models.md, implemented by Codex as 001 T021 = 002 T008).
export class HttpReviewSource implements ReviewSource {
  readonly demo = false;
  private sessionConnection: Promise<void> | null = null;

  constructor(private readonly api: OperatorApi) {}

  private ensureSession(): Promise<void> {
    if (this.api.connected) return Promise.resolve();
    if (this.sessionConnection === null) {
      this.sessionConnection = this.api.connect().finally(() => { this.sessionConnection = null; });
    }
    return this.sessionConnection;
  }

  async table(projectId: string, query: TableQuery): Promise<TablePage> {
    await this.ensureSession();
    const params = new URLSearchParams({ page: String(query.page), filter: query.filter });
    if(query.runtimeRunId)params.set('runtimeRunId',query.runtimeRunId);
    if(query.readiness)params.set('readiness',query.readiness);
    if (query.q.trim()) params.set('q', query.q.trim());
    const page=await this.api.get<TablePage>(`/v1/operator/projects/${encodeURIComponent(projectId)}/table?${params}`);
    if(query.selection&&(page.projectId!==projectId||!sameSelection(page.selection,query.selection)))throw new ApiError(502,'BRIDGE_PART_ECHO_INVALID',null,'Прив’язку частини не підтверджено.');
    return page;
  }

  async cell(projectId: string, rowId: string, field: string, runtimeRunId?:string, selection?:PartSelection): Promise<CellDetail> {
    await this.ensureSession();
    const path = [projectId, 'cells', rowId, field].map((part, i) => (i === 1 ? part : encodeURIComponent(part))).join('/');
    const detail=await this.api.get<CellDetail>(`/v1/operator/projects/${path}${partQuery(runtimeRunId)}`);
    if(selection&&!sameSelection(detail.selection,selection))throw new ApiError(502,'BRIDGE_PART_ECHO_INVALID',null,'Прив’язку частини не підтверджено.');
    return detail;
  }

  async markNotFound(projectId:string,rowId:string,input:NotFoundInput):Promise<NotFoundResult> {
    if(!Number.isSafeInteger(input.runtimeRunId)||input.runtimeRunId<=0||!/^[0-9a-f]{64}$/.test(input.expectedRevision))
      throw new ApiError(422,'ROW_NOT_FOUND_NOT_ALLOWED',null,'Сервер не надав прив’язку до рішення.');
    await this.ensureSession();
    const result=await this.api.post<NotFoundResult>(`/v1/operator/projects/${encodeURIComponent(projectId)}/rows/${encodeURIComponent(rowId)}/not-found`,{...input});
    if(result.requestId!==input.requestId||result.rowState!=='notFound'||typeof result.decisionId!=='string'
      ||!/^[0-9a-f-]{36}$/.test(result.decisionId)||!/^[0-9a-f]{64}$/.test(result.revisionAfter))
      throw new ApiError(502,'ROW_NOT_FOUND_UNCONFIRMED',null,'Результат рішення невідомий. Повторіть збережений запит.');
    return result;
  }

  async leaveEmpty(projectId:string,rowId:string,input:LeaveEmptyInput):Promise<LeaveEmptyResult> {
    const uuid=/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
    const digest=(value:unknown)=>typeof value==='string'&&/^[0-9a-f]{64}$/.test(value);
    if(!uuid.test(input.requestId)||!Number.isSafeInteger(input.runtimeRunId)||input.runtimeRunId<=0||!digest(input.expectedRevision))
      throw new ApiError(422,'ROW_LEAVE_EMPTY_NOT_ALLOWED',null,'Сервер не надав прив’язку до рішення.');
    await this.ensureSession();
    const result=await this.api.post<LeaveEmptyResult>(`/v1/operator/projects/${encodeURIComponent(projectId)}/rows/${encodeURIComponent(rowId)}/leave-empty`,{
      requestId:input.requestId,runtimeRunId:input.runtimeRunId,expectedRevision:input.expectedRevision,
    });
    if(!result||result.requestId!==input.requestId||result.projectId!==projectId||result.rowId!==rowId
      ||result.runtimeRunId!==input.runtimeRunId||result.rowState!=='leftEmpty'||typeof result.decisionId!=='string'||!uuid.test(result.decisionId)
      ||result.revisionBefore!==input.expectedRevision||!digest(result.revisionAfter)||!digest(result.cascadeDigest)
      ||(result.basisDigest!==undefined&&!digest(result.basisDigest))||typeof result.reasonCode!=='string'||!result.reasonCode.trim()
      ||typeof result.decidedAt!=='string'||!Number.isFinite(Date.parse(result.decidedAt)))
      throw new ApiError(502,'ROW_LEAVE_EMPTY_UNCONFIRMED',null,'Результат рішення невідомий. Повторіть збережений запит.');
    return result;
  }

  async run(projectId: string, rowId: string, field: string, input: ActionInput): Promise<void> {
    const {url, body} = reviewCommand(field, input);
    await this.ensureSession();
    try {
      const receipt = await this.api.post(url, body);
      if (!confirmedReviewCommand(receipt, {url, body}))
        throw new ApiError(502, 'DECISION_UNCONFIRMED', null, 'Результат рішення невідомий. Повторіть збережений запит.');
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        let fresh: CellDetail | null = null;
        try { fresh = await this.cell(projectId, rowId, field, input.runtimeRunId, input.selection); } catch { /* Keep the original conflict. */ }
        throw new ApiError(409, 'REVISION_CHANGED', fresh, 'Дані змінилися. Перегляньте свіжу клітинку.');
      }
      throw error;
    }
  }
}


export function reviewCommand(field: string, input: ActionInput) {
  const action = input.action;
  if (!action.runId || !action.targetKey || !/^[0-9a-f]{64}$/.test(action.expectedRevision)
    || (action.actionType === 'SELECT_CANDIDATE' && !action.candidateId)
    || (action.candidateId && action.candidateId !== action.targetKey)) {
    throw new ApiError(422, 'ACTION_NOT_SUPPORTED', null, 'Оновіть клітинку: сервер не надав прив’язку до команди.');
  }
  if (action.actionType === 'MANUAL_VALUE' && !input.manualValue?.trim()) {
    throw new ApiError(422, 'MANUAL_VALUE_REQUIRED', null, 'Введіть виправлення.');
  }
  const proof = input.correction;
  const locator = proof?.locator.trim();
  if (proof && (action.actionType !== 'MANUAL_VALUE' || !/^[0-9a-f]{64}$/.test(proof.evidenceRef)
      || !locator || locator.length < 8 || locator.length > 2000
      || (field === 'Specification' && !proof.parameter?.trim()))) {
    throw new ApiError(422, 'CORRECTION_PROOF_REQUIRED', null, 'Оберіть збережений доказ для цього товару.');
  }
  const queueAction = action.actionType === 'DEFER' || action.actionType === 'RESUME' || isPhotoAction(action.actionType);
  const command = action.actionType === 'SELECT_CANDIDATE' ? 'APPROVE'
    : action.actionType === 'MANUAL_VALUE' ? 'CORRECT' : action.actionType;
  return {url: `/v1/operator/runs/${encodeURIComponent(action.runId)}/${queueAction ? 'review-queue' : 'decisions'}`, body: {
    action: command, target_key: action.targetKey, expected_revision: action.expectedRevision,
    idempotency_key: input.idempotencyKey, reviewer: 'LOCAL_OPERATOR', reason: action.label,
    ...(queueAction ? { expected_queue_event_id: action.expectedQueueEventId ?? null }
      : { expected_decision_id: action.expectedDecisionId ?? null }),
    ...(command === 'CORRECT' ? { corrected_value: proof && field === 'Specification'
      ? { parameter: proof.parameter!.trim(), value: input.manualValue } : input.manualValue } : {}),
    ...(proof && locator ? { correction_proof: {
      version: 'OPERATOR_CORRECTION_V1', evidence_refs: [proof.evidenceRef],
      support_explanation: `Обраний збережений доказ: ${locator}`.slice(0, 2000),
      applicability_explanation: 'Оператор звірив нове значення з доказом для точного артикула та варіанта.',
      applicability_locator: locator, exact_item_confirmed: true,
    } } : {}),
    }};
}

export function confirmedReviewCommand(result: unknown, command: {url: string; body: Record<string, unknown>}): boolean {
  if (!result || typeof result !== 'object') return false;
  const value = result as Record<string, unknown>;
  const positiveId = (id: unknown) => typeof id === 'number' && Number.isSafeInteger(id) && id > 0;
  if (command.url.endsWith('/review-queue')) return positiveId(value.queueEventId);
  const runId = command.url.split('/').at(-2);
  return positiveId(value.decisionId) && typeof value.runId === 'string'
    && encodeURIComponent(value.runId) === runId && value.action === command.body.action
    && value.targetKey === command.body.target_key && value.revisionSha256 === command.body.expected_revision
    && value.idempotencyKey === command.body.idempotency_key;
}
