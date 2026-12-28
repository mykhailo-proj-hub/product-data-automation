/** Static read-model contracts only. API/storage payloads retain the original runtime
 * trust boundary; unknown diagnostic extensions are preserved, never validated here. */
interface DiagnosticRecord { [key: string]: unknown; }
interface CabinetProject extends DiagnosticRecord { projectId: string; manufacturer?: string; contextSummary?: string; ready?: boolean; reasonCode?: string; maxRows?: number; validatedRowCount?: number; }
interface CabinetRunSummary extends DiagnosticRecord { runId: string; projectId: string; rowCount?: number; gate?: string; status: string; }
interface CabinetActivity extends DiagnosticRecord { adapterRunId: number; runId: string; projectId?: string; reasonCode?: string | null; errorCode?: string | null; status: string; rowCounts?: Record<string, number>; }
interface OptionalOmission extends DiagnosticRecord { status: 'OMITTED'; value: ''; reason: string; requiresOperatorApproval: false; proof: DiagnosticRecord; proofSha256: string; }
interface Evidence extends DiagnosticRecord {
 optionalOmission?: boolean; finalEligible?: boolean;
 name?: string; value?: unknown; filename?: string; mimeType?: string; role?: string; kind?: string; sourceUrl?: string; url?: string; excerpt?: unknown; sourceExcerpt?: unknown;
 claimStatus?: string; claimScope?: string; reviewReason?: string; reviewRequired?: boolean; validationStatus?: string;
 page?: number; table?: number; row?: number; column?: number;
}
interface SourceFact extends Evidence { name: string; }
interface CabinetAsset extends Evidence { filename: string; }
interface PdfMappingOption extends DiagnosticRecord { fieldName: string; columnIndex: number; }
interface PhotoFlaw { kind: string; text: string; place: string; }
interface PhotoSelection { action?:'EXCLUDE'|'RESTORE'|null; state:'INCLUDED'|'EXCLUDED'; queueEventId:number|null; expectedRevision:string; canRestore?:boolean; excludedByTargetKeys?:string[]; reason?:string; }
interface ReviewTarget extends DiagnosticRecord { canExcludePhoto?:boolean; photoSelection?:PhotoSelection; optionalOmission?: boolean; kind: string; rowId: string | null; position: number; label: string; value?: unknown; sourceCell?: Evidence; mappingOptions?: PdfMappingOption[]; fieldName?: string; automaticAccepted?: boolean; approvalBlockReason?: string | null; canApprove?: boolean; canCorrect?: boolean; revisionSha256?: string; parentTargetKey?: string; parentDecisionId?: number; oldValue?: unknown; reviewer?: string; reason?: string; sources?: Evidence[]; proof?: CorrectionProof; correctionBlockReason?: string; }
interface CorrectionProof { version: 'OPERATOR_CORRECTION_V1'; evidence_refs: string[]; support_explanation: string; applicability_explanation: string; applicability_locator: string; exact_item_confirmed: boolean; }
interface CorrectionFormDraft { parameter: string; evidenceRef: string; support: string; applicability: string; locator: string; }
interface CorrectionEvidence extends Evidence { ref: string; }
interface ReviewDecision extends DiagnosticRecord { action: string; reason: string; state: string; decisionId: number; reviewer?: string; actorKind?: string; actorId?: string; carriedFrom?: {runId: string}; correctedValue?: unknown; targetKey: string; }
interface Measurement extends DiagnosticRecord { value?: unknown; method: string; status?: string; }
/** A shared optional projection lets existing field-name dispatch select specialist data.
 * Unrendered domain diagnostics remain unknown, rather than an untyped object graph. */
interface SpecialistEvidence extends DiagnosticRecord {
 status: string; value?: unknown; reason?: string; text?: string; inputValue?: unknown; values?: Record<string, Measurement>; missingFields?: string[];
 weightDecision?: { comment?: string }; autoDimensionDecision?: { status?: string };
 ledger?: Array<{ relation_decisions?: Array<{ claim?: { candidate_part?: string } }>; classification?: string; reason?: string }>;
 items?: unknown; issues?: unknown;
}
interface PreparedTextEntry extends DiagnosticRecord { position: number; field: string; preparationStatus: string; value?: unknown; issues: string[]; }
interface CabinetRow extends DiagnosticRecord {
 examination?: {code: string; label: string};
 documentCoverageStatus?: {code: string; label: string; documents: {captureId: string; code: string}[]; affectedFields: string[]};
 pageFilesStatus?: {label: string};
 optionalOmissions?: Record<string, OptionalOmission>;
 sourceReview?: {sources: ReviewSource[]}; specificationDraft?: SpecificationDraft;
 rowId: string; partNumber?: string; status: string; sourceUrl?: string; identityStatus?: string;
 fields?: SourceFact[]; assets?: CabinetAsset[]; fallback?: Evidence; automaticFields?: Record<string, SpecialistEvidence>;
 unitOfMeasure?: SpecialistEvidence; physicalMeasurements?: SpecialistEvidence; accessoriesResolution?: SpecialistEvidence; specificationPreview?: SpecialistEvidence; boxQtyInputReview?: SpecialistEvidence;
 physicalFinalPreview?: { values?: Record<string, Measurement> }; preparedTextFields?: { entries?: PreparedTextEntry[] };
}
interface AutomaticFieldPolicy extends DiagnosticRecord { automation?: string; requirement?: string; immutableInput?: boolean; }
interface InputColumn extends DiagnosticRecord { fieldName: string; selection: string; canPropose?: boolean; automation: string; immutable?: boolean; }
interface FinalSourceOptions extends DiagnosticRecord { facts?: Record<string, SourceFact>; assets?: Record<string, CabinetAsset>; corrections?: Record<string, SourceFact>; }
interface SourceBinding extends DiagnosticRecord { runId: string; reviewRevision: string; decisionDigest: string; textBrandRulesSha256?: string; photoSelectionSha256?:string; }
/** Mutable editor draft: mode-specific members are optional while an operator fills it.
 * Saving and backend validation continue to enforce each final-choice kind as before. */
interface FinalChoice extends DiagnosticRecord {
 base_sha256?: string; replacements?: Array<{parameter_key:string;correction_ref:string}>;
 rowId: string; field: string; kind: string; ref?: string; refs?: string[]; roles?: string[]; value?: string; catalogId?: string; reason?: string; searchComplete?: boolean;
 draftTransformation?: unknown; mediaPreparation?: DiagnosticRecord & { inputRefs?: string[]; allSourceRefs?:string[] };
}
interface CabinetRun extends CabinetRunSummary {
 reviewQueue?: {questions: ReviewQuestion[]; activeCount:number; deferredCount:number; nextTargetKey?:string; excludedPhotos?:ReviewQuestion[]; excludedPhotoCount?:number};
 rows: CabinetRow[]; reportKind?: string; reviewRevision: string; reviewTargets: Record<string, ReviewTarget>; currentDecisions?: Record<string, ReviewDecision>; latestDecisionIds?: Record<string, number>;
 decisions?: ReviewDecision[]; legacyDecisions?: unknown[]; finalVersions?: string[];
 variantResolution?: SpecialistEvidence; variantGroupProofs?: SpecialistEvidence; variantInputs?: unknown;
 finalSourceBinding?: SourceBinding; sourceBinding?: SourceBinding; finalSourceOptions?: Record<string, FinalSourceOptions>;
 correctionEvidenceOptions?: Record<string, CorrectionEvidence[]>;
 physicalFinalChoices?: FinalChoice[]; accessoriesFinalChoices?: FinalChoice[]; mediaProposals?: { choices?: FinalChoice[] }; proposal?: DiagnosticRecord & { choices?: FinalChoice[] };
 automaticFieldPolicies?: Record<string, AutomaticFieldPolicy>; inputColumns?: InputColumn[]; boxQtyPolicy?: { mode?: string };
}
interface ReviewBlock { name: string; entries: Array<[string, ReviewTarget]>; }
interface CabinetState {
 view: string; projects: CabinetProject[]; runs: CabinetRunSummary[]; activity: CabinetActivity[]; brandProjects?: CabinetProject[];
 run: CabinetRun | null; rowId: string | null | undefined; selectedKey: string | null; tab: string; search: string; exceptions: boolean; maxRows: number; projectId: string | null;
 loadEpoch: number; overviewEpoch: number; viewEpoch: number; decisionInFlight: boolean; launchInFlight: boolean; finalInFlight: boolean;
 editorChoices: Map<string, FinalChoice>; preparedEmptyGalleries: Map<string, string>; editorBinding: string | null; reviewBlockBinding: string | null; reviewBlockInitialized?: string; openReviewBlocks: Set<string>;
}
interface DecisionBody extends DiagnosticRecord { action: string; reviewer: string; reason: string; idempotency_key: string; expected_revision: string; target_key: string; expected_decision_id: number | null; corrected_value: string | {parameter: string;value: string} | null; correction_proof?: CorrectionProof; pdf_mapping?: { fieldName: string; columnIndex: number; unit: string; basis: string }; }
interface PendingDecision { runId: string; body: DecisionBody; }
interface PendingLaunch { body: { projectId: string; maxRows: number; requestId: string }; }
interface PendingFinal { runId: string; body: { source?: SourceBinding; choices: FinalChoice[] }; }
interface PendingBrandRules { projectId: string; body: { expected_revision: number; expected_context_sha256: string; idempotency_key: string; reviewer: string; reason: string; aliases: string[]; additional_guarded_names: string[] }; }
interface PendingRequests { decision: PendingDecision; launch: PendingLaunch; final: PendingFinal; 'brand-rules': PendingBrandRules; }
interface BrandRulesData extends DiagnosticRecord {
 active: { guardedNames?: string[]; aliases?: string[]; provenance: string; revision: number; contextCurrent?: boolean }; fixedGuards?: string[]; contextSha256: string;
 coverage?: { runs?: number; rows?: number; truncated?: boolean; notes?: string[] };
 candidates?: Array<{ name: string; removable?: boolean; examples?: Array<{ text?: string; runId?: string; rowId?: string; field?: string }> }>;
 history?: Array<{ revision: number; reviewer: string; createdAt: string; reason: string }>;
}
interface BrandRulesEditor { loading: boolean; data?: BrandRulesData; aliasesText: string; guardsText: string; reviewer: string; reason: string; confirmed: boolean; dirty?: boolean; error?: string | null; reloadConfirmed?: boolean; showReloadConfirm?: boolean; }
interface DialogContext { runId: string; revision: string; key: string; action: string; latestId: number | null; target: ReviewTarget; }
interface ExportCheck extends DiagnosticRecord { information?:Array<{code:'ABSENT_FROM_INPUT';severity:'INFO';canonicalField:string;reason:string;decisionRef:string}>; status: string; code?: string; planToken?:string; preview?:ExportPreview; issues?: Array<{ rowId?: string; field?: string; code?: string }>; }
interface ExportPreview {headers:string[];rows:Array<{rowId:string;sourceRow?:number;partNumber?:string;cells:Array<{columnIndex:number;header:string;field:string;value:unknown;method?:string}>}>;files?:Array<{filename:string;kind?:string;mimeType?:string;previewUrl?:string;byteSize?:number;rowIds?:string[]}>;}
interface ReviewSource {targetKey:string;sourceSha256:string;sourceUrl:string;canApprove:boolean;approved:boolean;decisionId:number|null;evidenceRef?:string;facts:ReviewSourceFact[];}
interface ReviewSourceFact {targetKey:string;name:string;value:unknown;canApproveInGroup:boolean;approved:boolean;decisionId:number|null;expectedRevision:string;evidenceRef?:string;}
interface ReviewQuestion {targetKey:string;rowId:string;kind:string;label:string;state:'ACTIVE'|'DEFERRED'|'EXCLUDED';expectedRevision:string;expectedDecisionId?:number|null;queueEventId:number|null;reason?:string;}
interface SpecificationDraft {baseSha256:string;items:Array<{parameterKey:string;parameter:string;value:unknown;refs:string[];status:string;issues:unknown[]}>;html:string;issues:unknown[];}
interface LaunchResult extends DiagnosticRecord { runId: string; adapterRunId: number; replayed: boolean; }
interface FinalVersionResult extends DiagnosticRecord { runId: string; }
interface BrandRulesSaveResult extends DiagnosticRecord { revision: number; }
interface CabinetDomElements {
 'decision-dialog': HTMLDialogElement; 'decision-form': HTMLFormElement; 'corrected-value': HTMLTextAreaElement;
 'exact-confirm': HTMLInputElement; 'pdf-field': HTMLSelectElement; 'pdf-unit': HTMLSelectElement; 'submit-decision': HTMLButtonElement; 'close-dialog': HTMLButtonElement; 'cancel-dialog': HTMLButtonElement;
 'launch-count': HTMLInputElement; message: HTMLElement; content: HTMLElement; crumb: HTMLElement; 'decision-title': HTMLElement; 'decision-target': HTMLElement; 'decision-summary': HTMLElement; 'decision-error': HTMLElement; 'mapping-area': HTMLElement; 'correction-area': HTMLElement; 'exact-area': HTMLElement;
}
type CabinetElementId = keyof CabinetDomElements | `brand-confirm-${string}`;
type CabinetElementById<K extends CabinetElementId> = K extends keyof CabinetDomElements ? CabinetDomElements[K] : HTMLInputElement;
