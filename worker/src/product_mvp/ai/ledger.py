"""Persistent at-most-once dispatch and global budget reservations.

All network work happens outside transactions. Unknown/SENT reservations survive
process death and are never released by a timer or an automatic retry.
"""
from decimal import Decimal
import psycopg
from psycopg.types.json import Jsonb
from product_mvp.ai.errors import AiBudgetExceeded, AiDraftError

class PostgresAiLedger:
    def __init__(self, database_url, *, connection_factory=None):
        self.connect = connection_factory or (lambda: psycopg.connect(database_url, connect_timeout=3))

    @staticmethod
    def _lock(c):
        c.execute("SET LOCAL lock_timeout='5s'")
        c.execute("SET LOCAL statement_timeout='15s'")
        c.execute("SELECT pg_advisory_xact_lock(913,13)")

    def reserve(self, *, project_id, product_row_id, key, fingerprint, amount, limit, metadata):
        if not amount.is_finite() or not limit.is_finite() or amount <= 0 or limit <= 0:
            raise AiBudgetExceeded('Invalid budget or reservation')
        with self.connect() as c:
            self._lock(c)
            existing=c.execute('SELECT id,fingerprint,status FROM ai_draft_requests WHERE project_id=%s AND request_key=%s',(project_id,key)).fetchone()
            if existing:
                raise AiDraftError('Request key already used; inspect persisted result, never redispatch')
            if not c.execute('SELECT id FROM product_rows WHERE project_id=%s AND id=%s',(project_id,product_row_id)).fetchone():
                raise AiDraftError('AI request row does not belong to project')
            # A local installation-wide cap, including legacy OpenAI usage.
            spent=c.execute("SELECT COALESCE(sum(cost_usd),0) FROM api_usage WHERE provider='openai'").fetchone()[0]
            pending,uncertain=c.execute("SELECT COALESCE(sum(reserved_usd) FILTER (WHERE status IN ('RESERVED','SENT','UNKNOWN')),0),count(*) FILTER (WHERE status IN ('UNKNOWN','OVER_BUDGET')) FROM ai_draft_requests").fetchone()
            if uncertain or spent+pending+amount>limit:
                raise AiBudgetExceeded('Shared AI budget exhausted or unresolved charge exists')
            return c.execute("INSERT INTO ai_draft_requests(project_id,product_row_id,request_key,fingerprint,metadata,reserved_usd,status) VALUES (%s,%s,%s,%s,%s,%s,'RESERVED') RETURNING id",(project_id,product_row_id,key,fingerprint,Jsonb(metadata),amount)).fetchone()[0]

    def sent(self, request_id):
        with self.connect() as c:
            self._lock(c)
            if c.execute("UPDATE ai_draft_requests SET status='SENT',updated_at=clock_timestamp() WHERE id=%s AND status='RESERVED'",(request_id,)).rowcount!=1:
                raise AiDraftError('Reservation cannot be dispatched again')

    def cancel(self, request_id):
        with self.connect() as c:
            c.execute("UPDATE ai_draft_requests SET status='CANCELLED',updated_at=clock_timestamp() WHERE id=%s AND status='RESERVED'",(request_id,))

    def unknown(self, request_id, code='UNCONFIRMED_CHARGE'):
        with self.connect() as c:
            c.execute("UPDATE ai_draft_requests SET status='UNKNOWN',error_code=%s,updated_at=clock_timestamp() WHERE id=%s AND status='SENT'",(code,request_id))

    def settle(self, request_id, usage, *, status, result=None, error_code=None):
        if status not in {'REVIEW','REJECTED','STALE'}: raise AiDraftError('Draft cannot become READY')
        with self.connect() as c:
            self._lock(c)
            r=c.execute('SELECT project_id,product_row_id,status,reserved_usd,usage_id FROM ai_draft_requests WHERE id=%s FOR UPDATE',(request_id,)).fetchone()
            if not r or r[2]!='SENT': raise AiDraftError('Request is not awaiting settlement')
            if (usage.project_id,usage.product_row_id)!=(r[0],r[1]): raise AiDraftError('Usage scope mismatch')
            uid=c.execute("INSERT INTO api_usage(project_id,product_row_id,job_run_id,provider,model,input_tokens,cached_input_tokens,output_tokens,cost_usd,latency_ms,request_id) VALUES (%s,%s,%s,'openai',%s,%s,%s,%s,%s,%s,%s) RETURNING id",(usage.project_id,usage.product_row_id,usage.job_run_id,usage.model,usage.input_tokens,usage.cached_input_tokens,usage.output_tokens,usage.cost_usd,usage.latency_ms,usage.request_id)).fetchone()[0]
            if usage.cost_usd>r[3]: status='OVER_BUDGET'; error_code='RESERVATION_EXCEEDED'
            c.execute('UPDATE ai_draft_requests SET status=%s,usage_id=%s,result=%s,error_code=%s,updated_at=clock_timestamp() WHERE id=%s',(status,uid,Jsonb(result) if result is not None else None,error_code,request_id))
            return status

    def summary(self):
        with self.connect() as c:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            spent=c.execute("SELECT COALESCE(sum(cost_usd),0) FROM api_usage WHERE provider='openai'").fetchone()[0]
            pending=c.execute("SELECT COALESCE(sum(reserved_usd),0) FROM ai_draft_requests WHERE status IN ('RESERVED','SENT','UNKNOWN')").fetchone()[0]
            states=dict(c.execute('SELECT status,count(*) FROM ai_draft_requests GROUP BY status').fetchall())
            return {'spentUsd':str(spent),'reservedUsd':str(pending),'states':states,'scope':'LOCAL_INSTALLATION_ALL_PROJECTS','readyForExport':False}

    def read(self, project_id, key):
        with self.connect() as c:
            r=c.execute('SELECT id,status,metadata,result,error_code,usage_id FROM ai_draft_requests WHERE project_id=%s AND request_key=%s',(project_id,key)).fetchone()
            if not r: raise AiDraftError('AI request not found')
            return dict(zip(('id','status','metadata','result','errorCode','usageId'),r))
