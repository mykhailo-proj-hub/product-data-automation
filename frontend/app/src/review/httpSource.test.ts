import { describe, expect, it } from 'vitest';
import { OperatorApi } from '../api';
import { HttpReviewSource } from './httpSource';
import type { ActionInput } from './types';

function commandReceipt(url: string, body: Record<string, unknown>) {
  return Response.json(url.endsWith('/review-queue') ? {queueEventId: 13} : {
    decisionId: 13, runId: url.split('/').at(-2), action: body.action, targetKey: body.target_key,
    revisionSha256: body.expected_revision, idempotencyKey: body.idempotency_key,
  });
}

it('selected reads carry an opaque member and reject absent or foreign echoes',async()=>{
 const selection={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'p-runtime-9007199254740993',number:2,count:2,rowCount:1};
 const urls:string[]=[];let echo:unknown=selection;
 const api=new OperatorApi(async(url)=>{urls.push(url);return Response.json(url.endsWith('/session')?{csrfToken:'test'}:{projectId:'p',selection:echo});});
 const source=new HttpReviewSource(api);
 await source.table('p',{page:1,filter:'all',q:'',runtimeRunId:selection.runtimeRunId,selection});
 await source.cell('p','row','Name',selection.runtimeRunId,selection);
 expect(urls.slice(1).every(url=>new URL(url,'https://test').searchParams.get('runtimeRunId')===selection.runtimeRunId)).toBe(true);
 for(const invalid of [undefined,{...selection,scopeHash:'old'},{...selection,number:1},{...selection,rowCount:2}]){
  echo=invalid;
  await expect(source.table('p',{page:1,filter:'all',q:'',runtimeRunId:selection.runtimeRunId,selection})).rejects.toMatchObject({code:'BRIDGE_PART_ECHO_INVALID'});
  await expect(source.cell('p','row','Name',selection.runtimeRunId,selection)).rejects.toMatchObject({code:'BRIDGE_PART_ECHO_INVALID'});
 }
});

it('conflict refresh remains bound to the submitted member without changing M04 body',async()=>{
 const selection={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'p-runtime-2',number:2,count:2,rowCount:1};
 const calls:{url:string;body:unknown}[]=[];
 const api=new OperatorApi(async(url,init)=>{calls.push({url,body:init?.body?JSON.parse(String(init.body)):null});if(url.endsWith('/session'))return Response.json({csrfToken:'test'});if(init?.method==='POST')return Response.json({detail:'FINAL_VERSION_SUPERSEDED'},{status:409});return Response.json({selection});});
 await expect(new HttpReviewSource(api).run('p','r','Name',{runtimeRunId:selection.runtimeRunId,selection,idempotencyKey:'same',action:{actionType:'APPROVE',label:'Approve',expectedRevision:'a'.repeat(64),runId:'opaque-server-command',targetKey:'server-target'}})).rejects.toMatchObject({code:'REVISION_CHANGED',detail:{selection}});
 expect(calls.at(-1)?.url).toContain('runtimeRunId=p-runtime-2');
 expect(calls.find(c=>c.body)?.body).not.toHaveProperty('selection');
 expect(calls.find(c=>c.body)?.body).not.toHaveProperty('runtimeRunId');
});

describe('M04 command transport', () => {
  it('records a Specification proposal with retained proof and without approval', async () => {
    const requests: Array<Record<string, unknown>> = [];
    const api = new OperatorApi(async (url, init) => {
      if (url.endsWith('/session')) return Response.json({ csrfToken: 'test' });
      requests.push(JSON.parse(String(init?.body)));
      return commandReceipt(url, requests.at(-1)!);
    });
    const input = {
      action: { actionType: 'MANUAL_VALUE', label: 'Виправити', expectedRevision: 'a'.repeat(64),
        runId: 'p-runtime-1', targetKey: 'b'.repeat(64), expectedDecisionId: 23 },
      manualValue: '24 V',
      correction: { evidenceRef: 'c'.repeat(64), locator: 'Operating voltage: 24 V', parameter: 'Voltage' },
      idempotencyKey: 'proof-test',
    } as ActionInput;
    await new HttpReviewSource(api).run('p', 'r', 'Specification', input);
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({
      action: 'CORRECT', expected_decision_id: 23, corrected_value: { parameter: 'Voltage', value: '24 V' },
      correction_proof: { version: 'OPERATOR_CORRECTION_V1', exact_item_confirmed: true,
        evidence_refs: ['c'.repeat(64)], applicability_locator: 'Operating voltage: 24 V' },
    });
  });
  for (const [actionType, command, route] of [
    ['APPROVE', 'APPROVE', 'decisions'], ['SELECT_CANDIDATE', 'APPROVE', 'decisions'],
    ['MANUAL_VALUE', 'CORRECT', 'decisions'], ['REJECT', 'REJECT', 'decisions'], ['DEFER', 'DEFER', 'review-queue'],
    ['RESUME', 'RESUME', 'review-queue'],
    ['EXCLUDE', 'EXCLUDE', 'review-queue'], ['RESTORE', 'RESTORE', 'review-queue'],
  ] as const) it(actionType, async () => {
    const requests: Array<{ url: string; body: Record<string, unknown> }> = [];
    const api = new OperatorApi(async (url, init) => {
      if (url.endsWith('/session')) return Response.json({ csrfToken: 'test' });
      requests.push({ url, body: JSON.parse(String(init?.body)) });
      return commandReceipt(url, requests.at(-1)!.body);
    });
    await api.connect();
    const input = { action: { actionType, expectedRevision: 'a'.repeat(64), label: 'Action',
      runId: 'p-runtime-1', targetKey: 'b'.repeat(64), expectedDecisionId: 12, expectedQueueEventId: 4,
      candidateId: actionType === 'SELECT_CANDIDATE' ? 'b'.repeat(64) : undefined }, manualValue: 'Edited', idempotencyKey: 'same-key' } as ActionInput;
    await new HttpReviewSource(api).run('p', 'r', 'Name', input);
    expect(requests[0]!.url).toBe(`/v1/operator/runs/p-runtime-1/${route}`);
    expect(requests[0]!.body).toMatchObject({ action: command, expected_revision: 'a'.repeat(64), target_key: 'b'.repeat(64), idempotency_key: 'same-key' });
    if (command === 'CORRECT') expect(requests[0]!.body.corrected_value).toBe('Edited');
    if (command === 'DEFER') expect(requests[0]!.body.expected_queue_event_id).toBe(4);
    else if (route === 'review-queue') expect(requests[0]!.body.expected_queue_event_id).toBe(4);
    else expect(requests[0]!.body.expected_decision_id).toBe(12);
  });
  it('rejects absent server binding without sending a command', async () => {
    const source = new HttpReviewSource(new OperatorApi());
    await expect(source.run('p', 'r', 'Name', { action: { actionType: 'APPROVE', label: 'A', expectedRevision: 'old' }, idempotencyKey: 'k' })).rejects.toMatchObject({ code: 'ACTION_NOT_SUPPORTED' });
  });
});

it('GET sends the initialized CSRF token while session bootstrap does not', async () => {
  const calls: Array<RequestInit | undefined> = [];
  const api = new OperatorApi(async (url, init) => {
    calls.push(init);
    return Response.json(url.endsWith('/session') ? { csrfToken: 'initialized-token' } : {});
  });
  await api.connect();
  await new HttpReviewSource(api).table('p', { page: 1, filter: 'all', q: '' });
  expect(calls[0]?.headers).toBeUndefined();
  expect(calls[1]?.headers).toEqual({ 'X-CSRF-Token': 'initialized-token' });
});

it('a command conflict refreshes once and never retries the write', async () => {
  let posts = 0;
  let reads = 0;
  const api = new OperatorApi(async (url, init) => {
    if (url.endsWith('/session')) return Response.json({ csrfToken: 'token' });
    if (init?.method === 'POST') { posts++; return Response.json({ detail: 'stale revision' }, { status: 409 }); }
    reads++; return Response.json({ cell: { revision: 'fresh' } });
  });
  await api.connect();
  await expect(new HttpReviewSource(api).run('p', 'r', 'Name', {
    action: { actionType: 'APPROVE', label: 'Approve', expectedRevision: 'a'.repeat(64), runId: 'run', targetKey: 'b'.repeat(64) }, idempotencyKey: 'key',
  })).rejects.toMatchObject({ code: 'REVISION_CHANGED', detail: { cell: { revision: 'fresh' } } });
  expect(posts).toBe(1); expect(reads).toBe(1);
});

describe('HTTP review session startup', () => {
  it('bootstraps a disconnected source before its first protected read', async () => {
    const calls: Array<{ url: string; headers?: HeadersInit }> = [];
    const api = new OperatorApi(async (url, init) => {
      calls.push({ url, headers: init?.headers });
      return Response.json(url.endsWith('/session') ? { csrfToken: 'startup-token' } : {});
    });
    expect(api.connected).toBe(false);
    await new HttpReviewSource(api).table('p', { page: 1, filter: 'all', q: '' });
    expect(calls.map(c => c.url)).toEqual(['/v1/operator/session', '/v1/operator/projects/p/table?page=1&filter=all']);
    expect(calls[1]?.headers).toEqual({ 'X-CSRF-Token': 'startup-token' });
  });

  it('shares one pending connection across concurrent table and cell reads', async () => {
    let sessionCalls = 0;
    let protectedCalls = 0;
    let resolveSession!: (response: Response) => void;
    const session = new Promise<Response>(resolve => { resolveSession = resolve; });
    const api = new OperatorApi(async (url, init) => {
      if (url.endsWith('/session')) { sessionCalls++; return session; }
      protectedCalls++;
      expect(init?.headers).toEqual({ 'X-CSRF-Token': 'shared-token' });
      return Response.json({});
    });
    const source = new HttpReviewSource(api);
    const table = source.table('p', { page: 1, filter: 'all', q: '' });
    const cell = source.cell('p', 'r', 'Name');
    expect(sessionCalls).toBe(1);
    expect(protectedCalls).toBe(0);
    resolveSession(Response.json({ csrfToken: 'shared-token' }));
    await Promise.all([table, cell]);
    expect(sessionCalls).toBe(1); expect(protectedCalls).toBe(2);
  });

  it('fails closed on an invalid session without protected reads or writes', async () => {
    const calls: string[] = [];
    const api = new OperatorApi(async url => { calls.push(url); return Response.json({ csrfToken: '' }); });
    const source = new HttpReviewSource(api);
    await expect(source.table('p', { page: 1, filter: 'all', q: '' })).rejects.toMatchObject({ code: 'SESSION_INVALID' });
    expect(calls).toEqual(['/v1/operator/session']);
    calls.length = 0;
    await expect(source.run('p', 'r', 'Name', {
      action: { actionType: 'APPROVE', label: 'Approve', expectedRevision: 'a'.repeat(64), runId: 'run', targetKey: 'b'.repeat(64) }, idempotencyKey: 'key',
    })).rejects.toMatchObject({ code: 'SESSION_INVALID' });
    expect(calls).toEqual(['/v1/operator/session']);
    expect(api.connected).toBe(false);
  });

  it('reuses an already connected session without another bootstrap', async () => {
    let sessions = 0;
    const api = new OperatorApi(async url => {
      if (url.endsWith('/session')) { sessions++; return Response.json({ csrfToken: 'existing-token' }); }
      return Response.json({});
    });
    await api.connect();
    const source = new HttpReviewSource(api);
    await source.table('p', { page: 1, filter: 'all', q: '' });
    await source.cell('p', 'r', 'Name');
    expect(sessions).toBe(1);
  });
});

it('connects before the first command and never retries a rejected POST', async () => {
  const calls: Array<{ url: string; headers?: HeadersInit }> = [];
  const api = new OperatorApi(async (url, init) => {
    calls.push({ url, headers: init?.headers });
    if (url.endsWith('/session')) return Response.json({ csrfToken: 'command-token' });
    return Response.json({ detail: 'Rejected command' }, { status: 403 });
  });
  await expect(new HttpReviewSource(api).run('p', 'r', 'Name', {
    action: { actionType: 'APPROVE', label: 'Approve', expectedRevision: 'a'.repeat(64), runId: 'run', targetKey: 'b'.repeat(64) }, idempotencyKey: 'key',
  })).rejects.toMatchObject({ status: 403 });
  expect(calls.map(c => c.url)).toEqual(['/v1/operator/session', '/v1/operator/runs/run/decisions']);
  expect(new Headers(calls[1]?.headers).get('X-CSRF-Token')).toBe('command-token');
});

it('ROW_NOT_FOUND has its own exact numeric command and preserves conflict codes',async()=>{
 for(const code of ['REVISION_CHANGED','ROW_NOT_FOUND_REQUEST_REUSED','ROW_NOT_FOUND_NOT_ALLOWED']){
  const posts:Array<{url:string;body:unknown}>=[];
  const api=new OperatorApi(async(url,init)=>{
   if(url.endsWith('/session'))return Response.json({csrfToken:'token'});
   posts.push({url,body:JSON.parse(String(init?.body))});
   return Response.json({detail:{code}},{status:409});
  });
  const body={requestId:'00000000-0000-4000-8000-000000000001',runtimeRunId:19,expectedRevision:'a'.repeat(64)};
  await expect(new HttpReviewSource(api).markNotFound('p','runtime-row-3',body)).rejects.toMatchObject({code});
  expect(posts).toEqual([{url:'/v1/operator/projects/p/rows/runtime-row-3/not-found',body}]);
 }
});


describe('ROW_LEAVE_EMPTY transport binding',()=>{
 const body={requestId:'00000000-0000-4000-8000-000000000001',runtimeRunId:19,expectedRevision:'a'.repeat(64)};
 const response={...body,projectId:'p',rowId:'r',decisionId:'00000000-0000-4000-8000-000000000002',rowState:'leftEmpty',
  revisionBefore:body.expectedRevision,revisionAfter:'b'.repeat(64),cascadeDigest:'c'.repeat(64),reasonCode:'DISCOVERY_INCOMPLETE',decidedAt:'2026-11-05T21:00:00Z'};
 it('uses the exact three-field body, session and CSRF with encoded route ids',async()=>{
  const calls:Array<{url:string;init?:RequestInit}>=[];
  const api=new OperatorApi(async(url,init)=>{calls.push({url,init});return Response.json(url.endsWith('/session')?{csrfToken:'rle-token'}:{...response,projectId:'p /',rowId:'r /'});});
  await expect(new HttpReviewSource(api).leaveEmpty('p /','r /',body)).resolves.toMatchObject({rowState:'leftEmpty'});
  expect(calls[1]!.url).toBe('/v1/operator/projects/p%20%2F/rows/r%20%2F/leave-empty');
  expect(JSON.parse(String(calls[1]!.init?.body))).toEqual(body);
  expect(new Headers(calls[1]!.init?.headers).get('X-CSRF-Token')).toBe('rle-token');
 });
 it('does not accept a response for a different command, scope or malformed audit binding',async()=>{
  for(const patch of [{requestId:'other'},{projectId:'other'},{rowId:'other'},{runtimeRunId:20},{decisionId:'bad'},
   {rowState:'notFound'},{revisionBefore:'d'.repeat(64)},{revisionAfter:'bad'},{cascadeDigest:'bad'},{reasonCode:''},{decidedAt:'bad'}]){
   const api=new OperatorApi(async(url)=>Response.json(url.endsWith('/session')?{csrfToken:'token'}:{...response,...patch}));
   await expect(new HttpReviewSource(api).leaveEmpty('p','r',body)).rejects.toMatchObject({code:'ROW_LEAVE_EMPTY_UNCONFIRMED'});
  }
 });
 it('preserves stale/denied/reused codes and never automatically retries a command',async()=>{
  for(const code of ['REVISION_CHANGED','ROW_LEAVE_EMPTY_NOT_ALLOWED','ROW_LEAVE_EMPTY_REQUEST_REUSED']){
   let posts=0;const api=new OperatorApi(async(url)=>{if(url.endsWith('/session'))return Response.json({csrfToken:'token'});
    posts++;return Response.json({detail:{code}},{status:409});});
   await expect(new HttpReviewSource(api).leaveEmpty('p','r',body)).rejects.toMatchObject({code});expect(posts).toBe(1);
  }
 });
});

it('readiness is explicit for Review and remains export by default for other consumers',async()=>{
 const urls:string[]=[];
 const api=new OperatorApi(async(url)=>{urls.push(url);return Response.json(url.endsWith('/session')?{csrfToken:'test'}:{projectId:'p'});});
 const source=new HttpReviewSource(api);
 for(const readiness of [undefined,'none','export'] as const)await source.table('p',{page:1,filter:'all',q:'',readiness});
 const modes=urls.filter(url=>!url.endsWith('/session')).map(url=>new URL(url,'https://test').searchParams.get('readiness'));
 expect(modes).toEqual([null,'none','export']);
});

it('C-07: an empty success response does not confirm a decision', async () => {
  const api = new OperatorApi(async url => Response.json(url.endsWith('/session') ? { csrfToken: 'test' } : {}));
  await expect(new HttpReviewSource(api).run('p', 'r', 'Name', {
    action: { actionType: 'APPROVE', label: 'Погодити', runId: 'run-1', targetKey: 'exact', expectedRevision: 'a'.repeat(64) },
    idempotencyKey: 'original-key',
  })).rejects.toMatchObject({ code: 'DECISION_UNCONFIRMED' });
});
