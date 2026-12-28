import { expect, test, vi } from 'vitest';
import { OperatorApi } from './api';

test('strict requestId bodies deduplicate without extra JSON fields and retain CSRF', async () => {
  let finish!: () => void;
  const gate = new Promise<void>(resolve => { finish = resolve; });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/session')) return new Response(JSON.stringify({csrfToken: 'test-token'}));
    await gate;
    return new Response(JSON.stringify({ok: true}));
  });
  const api = new OperatorApi(fetcher);
  await api.connect();
  const body = { requestId: 'same-request', projectId: 'p' };
  const first = api.post('/v1/operator/launch', body);
  const second = api.post('/v1/operator/launch', body);
  expect(first).toBe(second);
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetcher.mock.calls[1]![1]!.body as string)).toEqual(body);
  expect(fetcher.mock.calls[1]![1]!.headers).toMatchObject({'X-CSRF-Token': 'test-token'});
  finish();
  await first;
  await api.post('/v1/operator/launch', body);
  expect(fetcher).toHaveBeenCalledTimes(3);
});

test('different requestId bodies remain independent while pending', async () => {
  let finish!: () => void;
  const gate = new Promise<void>(resolve => { finish = resolve; });
  const fetcher = vi.fn(async (url: string) => {
    if (!url.endsWith('/session')) await gate;
    return new Response(JSON.stringify(url.endsWith('/session') ? {csrfToken: 't'} : {ok: true}));
  });
  const api = new OperatorApi(fetcher);
  await api.connect();
  const first = api.post('/x', {requestId: 'one'});
  const second = api.post('/x', {requestId: 'two'});
  expect(first).not.toBe(second);
  finish();
  await Promise.all([first, second]);
});

test('commandId and export token identities preserve their exact strict bodies',async()=>{
 const calls:RequestInit[]=[];
 const api=new OperatorApi(async(url,init)=>{if(init?.method==='POST')calls.push(init);return new Response(JSON.stringify(url.endsWith('/session')?{csrfToken:'t'}:{ok:true}));});
 await api.connect();
 await api.post('/admissions',{commandId:'admission',expected:{generation:1}});
 await api.post('/exports',{expected_plan_token:'plan',confirmed:true});
 expect(calls.map(call=>JSON.parse(call.body as string))).toEqual([{commandId:'admission',expected:{generation:1}},{expected_plan_token:'plan',confirmed:true}]);
});

test('empty, ambiguous and conflicting identities cannot silently coalesce',async()=>{
 let finish!:()=>void;const gate=new Promise<void>(resolve=>{finish=resolve;});
 const api=new OperatorApi(async(url)=>{if(!url.endsWith('/session'))await gate;return new Response(JSON.stringify(url.endsWith('/session')?{csrfToken:'t'}:{ok:true}));});
 await api.connect();
 await expect(api.post('/x',{requestId:''})).rejects.toMatchObject({code:'REQUEST_IDENTITY_REQUIRED'});
 await expect(api.post('/x',{requestId:'one',idempotency_key:'two'})).rejects.toMatchObject({code:'REQUEST_IDENTITY_REQUIRED'});
 const first=api.post('/x',{commandId:'one',value:1});
 await expect(api.post('/x',{commandId:'one',value:2})).rejects.toMatchObject({code:'REQUEST_KEY_CONFLICT'});
 const other=api.post('/y',{commandId:'one',value:2});expect(other).not.toBe(first);
 finish();await Promise.all([first,other]);
});

// Progress and preparation echo only the server's current references.
test('M02 admission command uses its server identity without hidden extra fields',async()=>{
 const posted:unknown[]=[];
 const api=new OperatorApi(async(url,init)=>{if(init?.method==='POST')posted.push(JSON.parse(init.body as string));return new Response(JSON.stringify(url.endsWith('/session')?{csrfToken:'t'}:{ok:true}));});
 await api.connect();const expected={activeTaskId:'task-7',producerGeneration:4};const preparedTask={taskId:'task-7',taskRevision:2,manifestSha256:'a'.repeat(64)};
 await api.post('/collection/admissions',{commandId:'local-command',expected,preparedTask});
 expect(posted).toEqual([{commandId:'local-command',expected,preparedTask}]);
});
