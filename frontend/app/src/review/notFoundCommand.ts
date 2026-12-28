import { ApiError, newIdempotencyKey } from '../api';
import type { NotFoundInput, Row } from './types';

const key=(project:string,row:string)=>`cabinet.not-found.${project}.${row}`;
export function canMarkNotFound(row:Row):boolean {
 return row.canMarkNotFound===true&&Number.isSafeInteger(row.runtimeRunId)&&Number(row.runtimeRunId)>0
  &&typeof row.notFoundRevision==='string'&&/^[0-9a-f]{64}$/.test(row.notFoundRevision);
}
export function hasPendingNotFound(project:string,rowId:string):boolean {return sessionStorage.getItem(key(project,rowId))!==null;}
export function pendingNotFound(project:string,rowId:string):NotFoundInput|null {
 const raw=sessionStorage.getItem(key(project,rowId));
 if(raw===null)return null;
 try{
  const p=JSON.parse(raw) as NotFoundInput;
  if(typeof p.requestId!=='string'||!/^[0-9a-f-]{36}$/.test(p.requestId)||!Number.isSafeInteger(p.runtimeRunId)
   ||p.runtimeRunId<=0||!/^[0-9a-f]{64}$/.test(p.expectedRevision))throw new Error();
  return p;
 }catch{throw new ApiError(409,'ROW_NOT_FOUND_PENDING_INVALID',null,'Збережений запит недоступний. Потрібна перевірка стану.');}
}
export function notFoundCommand(project:string,row:Row):NotFoundInput {
 const pending=pendingNotFound(project,row.rowId);
 if(pending)return pending;
 if(!canMarkNotFound(row))throw new ApiError(409,'ROW_NOT_FOUND_NOT_ALLOWED',null,'Оновіть таблицю перед рішенням.');
 const body={requestId:newIdempotencyKey(),runtimeRunId:row.runtimeRunId!,expectedRevision:row.notFoundRevision!};
 sessionStorage.setItem(key(project,row.rowId),JSON.stringify(body));
 return body;
}
export function finishNotFound(project:string,rowId:string):void {sessionStorage.removeItem(key(project,rowId));}
