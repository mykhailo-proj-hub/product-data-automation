// Only M01 may decide which rows block preparation. Never infer a blocker from
// a blank cell locally, or use a display index as the identity of a row.
type Fields = Record<string,unknown>;
export interface InputRow {rowId:string;sourceRow:number;partText:string|null}
interface Blocker {rowId:string;code:string;coordinate?:unknown}
interface Selection {
  keptRowIds:string[];excludedRowIds:string[];exclusionReasons:Record<string,string>;
  rowBlockers:Blocker[];structuralReady:boolean;inputSelectionReady:boolean;
  unresolvedGroups:unknown[];
}
interface RowView {
  expected:Fields;rows:InputRow[];selection:Selection;
}
export interface Exclusion {
  requestId:string;expected:Fields;command:{action:'INPUT_EXCLUDE';scopeRowIds:[string]};
}
const object=(v:unknown):v is Fields=>v!==null && typeof v==='object' && !Array.isArray(v);
const text=(v:unknown):v is string=>typeof v==='string' && v.length>0;
const sha=(v:unknown)=>text(v) && /^[a-f0-9]{64}$/.test(v);
const sameList=(a:unknown,b:string[])=>Array.isArray(a) && a.length===b.length && a.every((x,i)=>x===b[i]);
function sameFields(a:unknown,b:Fields) {
  return object(a) && Object.keys(a).length===Object.keys(b).length &&
    Object.keys(b).every(key=>Object.hasOwn(a,key) && a[key]===b[key]);
}

export function rowView(view:unknown,projectId:string):RowView|null {
  if(!object(view) || view.projectId!==projectId || !object(view.expected) || !object(view.selection))return null;
  const {expected,selection:s,rows}=view;
  if(!sha(expected.snapshotId) || expected.snapshotId!==s.snapshotId ||
     !sha(expected.selectionDigest) || expected.selectionDigest!==s.selectionDigest ||
     !Number.isInteger(expected.workflowRevision) || expected.workflowRevision!==view.workflowRevision ||
     !Number.isInteger(expected.selectionVersion) || expected.selectionVersion!==s.selectionVersion ||
     !Array.isArray(rows) || !rows.every(r=>object(r) && text(r.rowId) && Number.isInteger(r.sourceRow) &&
       Number(r.sourceRow)>0 && (r.partText==null || typeof r.partText==='string')) ||
     !Array.isArray(s.keptRowIds) || !Array.isArray(s.excludedRowIds) || !object(s.exclusionReasons) ||
     typeof s.structuralReady!=='boolean' || typeof s.inputSelectionReady!=='boolean' ||
     !Array.isArray(s.rowBlockers) || !Array.isArray(s.unresolvedGroups))return null;
  const ids=rows.map(r=>r.rowId);
  const kept=new Set(s.keptRowIds), excluded=new Set(s.excludedRowIds);
  const reasons=s.exclusionReasons;
  if(!s.excludedRowIds.every(id=>['duplicate_full_match','duplicate_not_selected','operator_input_exclusion'].includes(String(reasons[id]))) ||
     new Set(ids).size!==ids.length || new Set(rows.map(r=>r.sourceRow)).size!==ids.length ||
     ids.some(id=>kept.has(id)===excluded.has(id)) ||
     !sameList(s.keptRowIds,ids.filter(id=>kept.has(id))) ||
     !sameList(s.excludedRowIds,ids.filter(id=>excluded.has(id))) ||
     !s.rowBlockers.every(b=>object(b) && kept.has(b.rowId) && text(b.code) && b.severity==='ROW_BLOCKER'))return null;
  return {expected,rows,selection:s as unknown as Selection};
}

export function checkedPreview(data:unknown,view:RowView,intent:Exclusion) {
  if(!object(data) || !object(data.preview) || !text(data.previewDigest) || !sha(data.previewDigest) ||
     !sameFields(data.expected,view.expected) || !sameFields(intent.expected,view.expected))return null;
  const p=data.preview, id=intent.command.scopeRowIds[0], s=view.selection;
  const kept=s.keptRowIds.filter(x=>x!==id);
  const excluded=new Set([...s.excludedRowIds,id]);
  if(!s.rowBlockers.some(b=>b.rowId===id) || !s.keptRowIds.includes(id) || p.replay!==false ||
     p.snapshotId!==view.expected.snapshotId || p.selectionVersion!==view.expected.selectionVersion ||
     p.action!=='INPUT_EXCLUDE' || !sameList(p.scopeRowIds,[id]) || !sha(p.commandDigest) ||
     !sameList(p.keptRowIds,kept) || !sameList(p.excludedRowIds,view.rows.filter(r=>excluded.has(r.rowId)).map(r=>r.rowId)) ||
     !sameFields(p.exclusionReasons,{...s.exclusionReasons,[id]:'operator_input_exclusion'}) ||
     typeof p.inputSelectionReady!=='boolean' || p.structuralReady!==s.structuralReady)return null;
  return {body:{...intent,previewDigest:data.previewDigest},count:kept.length,ready:p.inputSelectionReady};
}

type Packet={url:string;body:Fields};
export function exclusionRequest(sent:Packet,url:string) {
  const b=sent.body, c=b.command;
  return sent.url===url && Object.keys(b).length===4 && text(b.requestId) && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(b.requestId) && sha(b.previewDigest) &&
    object(b.expected) && sha(b.expected.snapshotId) && sha(b.expected.selectionDigest) &&
    Number.isInteger(b.expected.workflowRevision) && Number.isInteger(b.expected.selectionVersion) &&
    object(c) && Object.keys(c).length===2 && c.action==='INPUT_EXCLUDE' &&
    Array.isArray(c.scopeRowIds) && c.scopeRowIds.length===1 && text(c.scopeRowIds[0]);
}

export function exclusionReceipt(data:unknown,sent:Packet,projectId:string) {
  if(!object(data) || !object(data.receipt) || !object(sent.body.expected) || !object(sent.body.command))return false;
  const r=data.receipt, basis=sent.body.expected;
  const current=rowView(data.workflow,projectId);
  if(!current || typeof data.replayed!=='boolean' || r.format!=='M01_WORKFLOW_RECEIPT_V1' ||
    r.projectId!==projectId || r.commandKind!=='selection/apply' || r.requestId!==sent.body.requestId ||
    r.actorScope!=='LOCAL_OPERATOR' || !sha(r.commandSha256) || r.workflowRevision!==Number(basis.workflowRevision)+1)return false;
  // A replay can return a newer workflow alongside the original receipt. Always
  // fetch the current view again; never install a command reply as current data.
  if(data.replayed && Number(current.expected.workflowRevision)>r.workflowRevision)return true;
  const ids=sent.body.command.scopeRowIds;
  return current.expected.workflowRevision===r.workflowRevision && current.expected.snapshotId===basis.snapshotId &&
    current.expected.selectionVersion===Number(basis.selectionVersion)+1 && Array.isArray(ids) &&
    current.selection.excludedRowIds.includes(ids[0]) && current.selection.exclusionReasons[ids[0]]==='operator_input_exclusion';
}
