// Client for /v1/operator/... with the same session and replay protection as the legacy cabinet:
// GET /v1/operator/session gives a CSRF token, every write carries X-CSRF-Token and an idempotency_key.

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly detail: unknown;

  constructor(status: number, code: string | null, detail: unknown, message: string) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

type Fetch = (input: string, init?: RequestInit) => Promise<Response>;

const SESSION_TIMEOUT_MS = 10_000;
const CSRF_PATTERN = /^[^\s\x00-\x1f\x7f]{1,512}$/;
const SESSION_URL = '/v1/operator/session';

export function newIdempotencyKey(): string {
  return crypto.randomUUID();
}

async function errorFrom(response: Response): Promise<ApiError> {
  const text = await response.text();
  let detail: unknown = text;
  try {
    detail = (JSON.parse(text) as { detail?: unknown }).detail ?? text;
  } catch {
    // Plain-text error body.
  }
  const code = typeof detail === 'object' && detail !== null && typeof (detail as { code?: unknown }).code === 'string'
    ? (detail as { code: string }).code
    : typeof detail==='string'&&new Set(['M01_PROJECT_REQUIRED','PROJECT_NOT_FOUND','PROJECT_NOT_READY','BRIDGE_PART_SELECTION_REQUIRED','BRIDGE_PART_NOT_CURRENT','BRIDGE_PART_CATALOGUE_INVALID','BRIDGE_PART_CATALOGUE_UNAVAILABLE','FINAL_VERSION_SUPERSEDED','WRITEBACK_UNRESOLVED_REQUEST','WRITEBACK_PLAN_INTEGRITY_FAILED','WRITEBACK_COVERAGE_INTEGRITY_FAILED','WRITE_TARGET_NOT_ALLOWED','AUTHORITY_NOT_CURRENT']).has(detail)?detail:null;
  const message = typeof detail === 'string' ? detail : code ?? `HTTP ${response.status}`;
  return new ApiError(response.status, code, detail, message);
}

export class OperatorApi {
  private csrf: string | null = null;
  private sessionRequest: Promise<void> | null = null;
  private readonly inFlight = new Map<string, { payload: string; request: Promise<unknown> }>();

  constructor(private readonly fetchImpl: Fetch = (input, init) => fetch(input, init)) {}

  get connected(): boolean {
    return this.csrf !== null;
  }

  connect(): Promise<void> {
    this.sessionRequest ??= this.bootstrap().finally(() => { this.sessionRequest = null; });
    return this.sessionRequest;
  }

  private async bootstrap(): Promise<void> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), SESSION_TIMEOUT_MS);
    try {
      const session = await this.get<{ csrfToken?: unknown }>(SESSION_URL, controller.signal);
      if (typeof session.csrfToken !== 'string' || !CSRF_PATTERN.test(session.csrfToken)) {
        throw new ApiError(502, 'SESSION_INVALID', null, 'Сервіс повернув некоректну сесію.');
      }
      this.csrf = session.csrfToken;
    } finally {
      clearTimeout(timer);
    }
  }

  async get<T>(url: string, signal?: AbortSignal): Promise<T> {
    if (url !== SESSION_URL && !this.connected &&
        /^\/v1\/(operator\/|exports\/|projects\/[^/]+\/snapshots\/latest)/.test(url)) {
      await this.connect();
    }
    const response = await this.fetchImpl(url, { credentials: 'same-origin', cache: 'no-store', signal,
      ...(this.csrf === null ? {} : { headers: { 'X-CSRF-Token': this.csrf } }),
    });
    if (!response.ok) {
      const error = await errorFrom(response);
      if (error.status === 403 && error.detail === 'Operator session required') this.csrf = null;
      throw error;
    }
    return response.json() as Promise<T>;
  }

  // One request per idempotency key: a double click reuses the pending promise instead of sending twice (SC-005).
  post<T>(url: string, body: ({ idempotency_key: string } | { requestId: string } | { commandId: string } | { expected_plan_token: string }) & Record<string, unknown>): Promise<T> {
    const identities = ['idempotency_key', 'requestId', 'commandId', 'expected_plan_token']
      .filter(name => Object.hasOwn(body, name));
    const identity = identities[0];
    if (identities.length !== 1 || !identity || typeof body[identity] !== 'string' || !(body[identity] as string).trim()) {
      return Promise.reject(new ApiError(422, 'REQUEST_IDENTITY_REQUIRED', null, 'Потрібен один непорожній ідентифікатор дії.'));
    }
    const key = JSON.stringify([url, identity, body[identity]]);
    const payload = JSON.stringify(body);
    const pending = this.inFlight.get(key);
    if (pending) {
      if (pending.payload !== payload) return Promise.reject(new ApiError(409, 'REQUEST_KEY_CONFLICT', null, 'Цей запит уже пов’язаний з іншими даними.'));
      return pending.request as Promise<T>;
    }
    const request = this.send<T>(url, body).finally(() => this.inFlight.delete(key));
    this.inFlight.set(key, { payload, request });
    return request;
  }

  private async send<T>(url: string, body: unknown): Promise<T> {
    if (this.csrf === null) throw new ApiError(503, 'SESSION_NOT_READY', null, 'Сесію ще не підключено. Повторіть підключення.');
    const response = await this.fetchImpl(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': this.csrf },
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      const error = await errorFrom(response);
      if (error.status === 401 || error.status === 403) this.csrf = null;
      throw error;
    }
    return response.json() as Promise<T>;
  }
}
