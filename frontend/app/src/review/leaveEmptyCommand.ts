import { ApiError, newIdempotencyKey } from '../api';
import type { LeaveEmptyInput, Row } from './types';

export const LEFT_EMPTY_CONFIRMATION='У цей рядок нічого не запишеться. Причину буде вказано у звіті.';
const key=(project:string,row:string)=>`cabinet.leave-empty.${project}.${row}`;
const uuid=/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const revision=/^[0-9a-f]{64}$/;
export function canLeaveEmpty(row:Row):boolean {
 return row.canLeaveEmpty===true&&Number.isSafeInteger(row.runtimeRunId)&&Number(row.runtimeRunId)>0
  &&typeof row.leaveEmptyRevision==='string'&&revision.test(row.leaveEmptyRevision);
}
export function hasPendingLeaveEmpty(project:string,rowId:string):boolean {return sessionStorage.getItem(key(project,rowId))!==null;}
export function pendingLeaveEmpty(project:string,rowId:string):LeaveEmptyInput|null {
 const raw=sessionStorage.getItem(key(project,rowId));
 if(raw===null)return null;
 try{
  const p=JSON.parse(raw) as LeaveEmptyInput;
  if(!p||Object.keys(p).sort().join(',')!=='expectedRevision,requestId,runtimeRunId'
   ||typeof p.requestId!=='string'||!uuid.test(p.requestId)||!Number.isSafeInteger(p.runtimeRunId)
   ||p.runtimeRunId<=0||typeof p.expectedRevision!=='string'||!revision.test(p.expectedRevision))throw new Error();
  return p;
 }catch{throw new ApiError(409,'ROW_LEAVE_EMPTY_PENDING_INVALID',null,'Збережений запит недоступний. Потрібна перевірка стану.');}
}
// Pending identity reconciles an earlier explicit action; it never grants a new capability.
export function leaveEmptyCommand(project:string,row:Row):LeaveEmptyInput {
 const pending=pendingLeaveEmpty(project,row.rowId);
 if(pending)return pending;
 if(!canLeaveEmpty(row))throw new ApiError(409,'ROW_LEAVE_EMPTY_NOT_ALLOWED',null,'Оновіть таблицю перед рішенням.');
 const body={requestId:newIdempotencyKey(),runtimeRunId:row.runtimeRunId!,expectedRevision:row.leaveEmptyRevision!};
 sessionStorage.setItem(key(project,row.rowId),JSON.stringify(body));
 return body;
}
export function finishLeaveEmpty(project:string,rowId:string):void {sessionStorage.removeItem(key(project,rowId));}
