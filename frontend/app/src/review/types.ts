import type { PartSelection } from './bridgeParts';
// Shapes of the two read models (specs/002-operator-cabinet-redesign/contracts/read-models.md).
import type { CellState } from '../components/StatePill';

export type DecisionState = Exclude<CellState, 'notFound' | 'excludedCopy' | 'leftEmpty'>;
export type RowState = 'ready' | 'needsDecision' | 'notFound' | 'excludedCopy' | 'collecting' | 'leftEmpty';
export type Filter = 'all' | 'needsDecision' | 'blocked';
export type ReviewBlocker = 'EVIDENCE_CONFLICT' | 'ROW_BLOCKED';

export interface Cell {
  field: string;
  display: string;
  state: DecisionState;
  count?: number;
  revision: string;
  emptySourceReason?: string;
  optionalOmission?: boolean;
  questionState?: 'ACTIVE' | 'DEFERRED';
  hasDeferredQuestion?: boolean;
}

export interface EmptySourceNotice {noticeCode:string;unreadDocumentCount?:number;unreadDocumentReferenceCount?:number;rejectedInferenceCount?:number;}
export interface EmptySourceSummary {
  total: number;
  byField: Record<string,number>;
  byReason: Record<string,number>;
  cells: Array<{rowId:string;field:string;reasonCode:string;columnIndex?:number;notices?:EmptySourceNotice[]}>;
}

export interface Row {
  rowId: string;
  sourceRow: number;
  part: string;
  rowState: RowState;
  rowReason?: string;
  blocker?: ReviewBlocker;
  examination?: { code: string; label: string; status?: 'BLOCKED'; absencePower?: 'NONE'; retryAfterMilliseconds?: number };
  documentCoverageStatus?: { code: string; label: string; documents: { captureId: string; code: string }[] };
  copyOfSourceRow?: number;
  copyOfRowId?: string;
  copyOfPage?: number;
  canMarkNotFound?: boolean;
  canLeaveEmpty?: boolean;
  leaveEmptyRevision?: string | null;
  runtimeRunId?: number;
  notFoundRevision?: string | null;
  cells: Cell[];
}

export interface TablePage {
  selection?:PartSelection;
  projectId: string;
  projectName: string;
  asOf: string;
  columns: string[];
  decisionsLeft: number;
  decisionsTotal: number;
  page: number;
  pageSize: number;
  total: number;
  rows: Row[];
  result: { canCreate: boolean; reason: string | null; package?: {reason: string; cells: Array<{sourceRow: number | null; field: string}>}; information?: Array<{code:'ABSENT_FROM_INPUT';severity:'INFO';canonicalField:string;reason:string;decisionRef:string}> };
}

export interface Source {
  kind: 'page' | 'pdf';
  label: string;
  url: string;
  page?: number;
  excerpt: string;
  highlight?: { start: number; end: number };
}

export interface Candidate {
  candidateId: string;
  value: string;
  unit?: string;
  source: Source;
  decision?: 'APPROVE' | 'REJECT';
  correction?: { originalValue: string };
  photo?: { state: 'INCLUDED' | 'EXCLUDED'; canRestore: boolean; runId: string; reviewRevision: string };
  archivedDocument?: { runId: string; reviewRevision: string };
}

export interface CorrectionSource { ref: string; locator: string; source: Source }
export interface CorrectionDraft { value: string; parameter: string; reference: string }
export interface CorrectionInput { evidenceRef: string; locator: string; parameter?: string }

export type ActionType = 'APPROVE' | 'SELECT_CANDIDATE' | 'MANUAL_VALUE' | 'REJECT' | 'DEFER' | 'RESUME' | 'EXCLUDE' | 'RESTORE';

export const isPhotoAction = (action: ActionType) => action === 'EXCLUDE' || action === 'RESTORE';

export interface CellAction {
  actionType: ActionType;
  label: string;
  expectedRevision: string;
  candidateId?: string;
  runId?: string;
  targetKey?: string;
  expectedDecisionId?: number | null;
  expectedQueueEventId?: number | null;
}

export interface CellDetail {
  selection?:PartSelection;
  cell: Cell & { rowId: string; part: string; sourceRow: number };
  note: string | null;
  rowReason?: string;
  blocker?: ReviewBlocker;
  examination?: { code: string; label: string; status?: 'BLOCKED'; absencePower?: 'NONE'; retryAfterMilliseconds?: number };
  documentCoverageStatus?: { code: string; label: string; documents: { captureId: string; code: string }[] };
  rowState?: RowState;
  candidates: Candidate[];
  correctionSources?: CorrectionSource[];
  actions: CellAction[];
  details: Array<[string, string]>;
}

export interface TableQuery {
  readiness?: 'none' | 'export';
  runtimeRunId?:string;
  selection?:PartSelection;
  page: number;
  filter: Filter;
  q: string;
}

export interface ActionInput {
  action: CellAction;
  manualValue?: string;
  correction?: CorrectionInput;
  idempotencyKey: string;
  runtimeRunId?:string;
  selection?:PartSelection;
}

export interface NotFoundInput {requestId:string;runtimeRunId:number;expectedRevision:string;}
export interface NotFoundResult {requestId:string;decisionId:string;rowState:'notFound';revisionAfter:string;}

export interface LeaveEmptyInput {requestId:string;runtimeRunId:number;expectedRevision:string;}
export interface LeaveEmptyResult {
 requestId:string;projectId:string;rowId:string;runtimeRunId:number;decisionId:string;rowState:'leftEmpty';
 revisionBefore:string;revisionAfter:string;cascadeDigest:string;reasonCode:string;decidedAt:string;basisDigest?:string;
}

export interface ReviewSource {
  readonly demo: boolean;
  leaveEmpty(projectId:string,rowId:string,input:LeaveEmptyInput):Promise<LeaveEmptyResult>;
  markNotFound(projectId:string,rowId:string,input:NotFoundInput):Promise<NotFoundResult>;
  table(projectId: string, query: TableQuery): Promise<TablePage>;
  cell(projectId: string, rowId: string, field: string, runtimeRunId?:string, selection?:PartSelection): Promise<CellDetail>;
  run(projectId: string, rowId: string, field: string, input: ActionInput): Promise<void>;
}
