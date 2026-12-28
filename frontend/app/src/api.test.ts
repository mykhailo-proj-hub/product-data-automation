import { describe, expect, test, vi } from 'vitest';
import { ApiError, OperatorApi } from './api';

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

test('known string detail codes normalize narrowly and preserve detail/status',async()=>{
 for(const detail of ['M01_PROJECT_REQUIRED','BRIDGE_PART_NOT_CURRENT','BRIDGE_PART_CATALOGUE_UNAVAILABLE','FINAL_VERSION_SUPERSEDED','WRITEBACK_UNRESOLVED_REQUEST']){
  const api=new OperatorApi(async()=>json(409,{detail}));
  await expect(api.get('/selected')).rejects.toMatchObject({code:detail,detail,status:409});
 }
 await expect(new OperatorApi(async()=>json(409,{detail:'some human text'})).get('/x')).rejects.toMatchObject({code:null,detail:'some human text'});
});

describe('OperatorApi', () => {
  test('first project reads share a session bootstrap before fetching data', async () => {
    let issued = false;
    const fetchImpl = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/v1/operator/session') {
        await Promise.resolve();
        issued = true;
        return json(200, { csrfToken: 'test-token' });
      }
      return issued && init?.credentials === 'same-origin' ? json(200, { data: true }) : json(403, {});
    });
    const api = new OperatorApi(fetchImpl);
    const routes = ['/v1/operator/projects?view=summary', '/v1/exports/TEST-runtime-1/check'];
    await expect(Promise.all(routes.map(route => api.get(route)))).resolves.toEqual([{ data: true }, { data: true }]);
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual(['/v1/operator/session', ...routes]);
  });

  test('writes need a session and carry the CSRF token', async () => {
    const fetchImpl = vi.fn(async (url: string) =>
      url.endsWith('/session') ? json(200, { csrfToken: 'token-1' }) : json(200, { ok: true }));
    const api = new OperatorApi(fetchImpl);

    await expect(api.post('/v1/operator/x', { idempotency_key: 'k0' })).rejects.toMatchObject({ code: 'SESSION_NOT_READY' });
    await api.connect();
    await api.post('/v1/operator/x', { idempotency_key: 'k1' });

    const [, init] = fetchImpl.mock.calls.at(-1)! as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>)['X-CSRF-Token']).toBe('token-1');
  });

  test('a repeated action with the same key is sent once', async () => {
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    const fetchImpl = vi.fn(async (url: string) => {
      if (url.endsWith('/session')) return json(200, { csrfToken: 't' });
      await gate;
      return json(200, { ok: true });
    });
    const api = new OperatorApi(fetchImpl);
    await api.connect();

    const first = api.post('/v1/operator/x', { idempotency_key: 'same' });
    const second = api.post('/v1/operator/x', { idempotency_key: 'same' });
    release();
    await Promise.all([first, second]);

    expect(fetchImpl.mock.calls.filter(([url]) => url === '/v1/operator/x')).toHaveLength(1);
  });

  test('server error codes are exposed and an expired session is dropped', async () => {
    const fetchImpl = vi.fn(async (url: string) =>
      url.endsWith('/session') ? json(200, { csrfToken: 't' }) : json(403, { detail: { code: 'WRITE_TARGET_NOT_ALLOWED' } }));
    const api = new OperatorApi(fetchImpl);
    await api.connect();

    const error = await api.post('/v1/operator/x', { idempotency_key: 'k' }).catch(e => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 403, code: 'WRITE_TARGET_NOT_ALLOWED' });
    expect(api.connected).toBe(false);
  });

  test('a malformed session token is rejected', async () => {
    const api = new OperatorApi(async () => json(200, { csrfToken: 'bad token' }));
    await expect(api.connect()).rejects.toMatchObject({ code: 'SESSION_INVALID' });
    expect(api.connected).toBe(false);
  });
});
