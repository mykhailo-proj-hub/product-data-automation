import { useEffect, useRef, useState, type ReactNode } from 'react';
import { ApiError } from '../api';
import { operatorApi } from '../services';
import { readLocal, writeLocal } from '../storage';

export function runtimeContextHint(code:string|null):string|undefined {
  if(code==='M01_RUNTIME_BASE_CONTEXT_REQUIRED'||code==='BRIDGE_M01_RUNTIME_BASE_CONTEXT_REQUIRED')
    return 'Для пошуку потрібні налаштування виробника. Попросіть адміністратора перевірити, чи встановлено погоджений базовий контекст.';
  if(code==='M01_RUNTIME_CONTEXT_WIDENING'||code==='BRIDGE_M01_RUNTIME_CONTEXT_WIDENING')
    return 'Налаштування виходять за погоджені межі. Звірте бренди, адреси джерел, посилання в коментарях і правило для Box Qty. За потреби зверніться до адміністратора.';
}

export function collectionError(error:unknown):string|undefined {
  if(!(error instanceof ApiError)||error.status!==503)return;
  if(error.code==='COLLECTION_UNAVAILABLE')
    return 'Не вдалося перевірити стан пошуку. Якщо помилка повторюється, попросіть адміністратора перевірити стан служби й налаштування виробника.';
  const hint=runtimeContextHint(error.code);
  if(hint)return hint;
}

export function friendlyError(error: unknown): string {
  const hint=collectionError(error);
  if(hint)return hint;
  if (error instanceof ApiError && error.status === 409) return 'Дані змінилися. Оновіть сторінку та перевірте налаштування.';
  if (error instanceof ApiError && [401,403].includes(error.status)) return 'Потрібно відновити доступ до кабінету. Оновіть сторінку.';
  return 'Не вдалося отримати підтвердження від сервера. Повторіть той самий запит.';
}

export function useLoad<T>(url: string | null) {
  const [data,setData] = useState<T | null>(null);
  const [error,setError] = useState('');
  const [errorCode,setErrorCode] = useState<string|null>(null);
  const [status,setStatus] = useState(0);
  const [attempt,setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController(); setData(null); setError('');setErrorCode(null);setStatus(0);
    if (url === null) return;
    operatorApi.get<T>(url,controller.signal).then(value => { if (!controller.signal.aborted) setData(value); })
      .catch(reason => { if (!controller.signal.aborted) {setError(friendlyError(reason));setErrorCode(reason instanceof ApiError ? reason.code : null);setStatus(reason instanceof ApiError ? reason.status : 0);} });
    return () => controller.abort();
  },[url,attempt]);
  return {data,error,errorCode,status,reload: () => setAttempt(n => n+1)};
}

type CommandBody = ({requestId:string}|{commandId:string}|{expected_plan_token:string}|{idempotency_key:string}) & Record<string,unknown>;
interface PendingCommand {url:string;body:CommandBody;}
interface CommandOptions {
  validateResponse?:(result:unknown,command:Readonly<PendingCommand>)=>boolean;
  // For commands requiring a durable identity, validate saved retries as well as new intents.
  durableRequest?:(command:Readonly<PendingCommand>)=>boolean;
  onRefused?:(error:ApiError)=>void;
}
function savedCommand(key:string):PendingCommand|null {
  try {
    const value=JSON.parse(sessionStorage.getItem(key)||'null') as PendingCommand|null;
    return value && typeof value.url==='string' && /^\/(v1\/operator\/|operator\/projects\/)/.test(value.url) && value.body && typeof value.body==='object' ? value : null;
  } catch { return null; }
}

// Uncertain commands retain their exact body and identity across navigation and reload.
export function useCommand(scope='default',options:CommandOptions={}) {
  const storageKey=`cabinet.command.${scope}`;
  const stored=savedCommand(storageKey);
  const invalid=stored && options.durableRequest && !options.durableRequest(stored);
  const pending=useRef<PendingCommand|null>(invalid?null:stored);
  const running=useRef(false);
  const refreshSession=useRef(false);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState(invalid?'Збережений запит не відповідає цій дії. Звірте актуальні дані перед новою дією.':pending.current?'Є незавершений запит. Повторіть його, щоб перевірити результат.':'');
  const [uncertain,setUncertain]=useState(Boolean(pending.current));
  function persist() {
    try {
      if(!pending.current){sessionStorage.removeItem(storageKey);return true;}
      const copy=JSON.stringify(pending.current);
      sessionStorage.setItem(storageKey,copy);
      return !options.durableRequest || sessionStorage.getItem(storageKey)===copy;
    }catch{return false;}
  }
  async function run<T>(url:string,body:CommandBody):Promise<T|null> {
    if(running.current)return null;
    if(pending.current && pending.current.url!==url){setError('Спочатку повторіть незавершений запит.');return null;}
    const next=pending.current ?? {url,body:structuredClone(body)};
    if(options.durableRequest && !options.durableRequest(next)){
      setError('Збережений запит не відповідає цій дії. Запит не надіслано.');return null;
    }
    const previous=pending.current;
    pending.current=next;
    if(!persist() && options.durableRequest){
      pending.current=previous;
      setError('Не вдалося зберегти запит. Нічого не надіслано. Перевірте сховище браузера.');return null;
    }
    running.current=true;setBusy(true);setError('');
    try {
      if(!operatorApi.connected||refreshSession.current){
        await operatorApi.connect();
        refreshSession.current=false;
      }
      const result=await operatorApi.post<T>(pending.current.url,pending.current.body);
      if(options.validateResponse&&!options.validateResponse(result,pending.current))throw new Error('Unconfirmed command response');
      pending.current=null;persist();setUncertain(false);return result;
    } catch(reason) {
      // An auth refusal cannot settle a previous attempt that may have committed.
      if(options.durableRequest&&previous&&reason instanceof ApiError&&[401,403].includes(reason.status)){
        refreshSession.current=true;setUncertain(true);
        setError('Потрібно відновити доступ до кабінету. Повторіть незавершений запит.');return null;
      }
      if(reason instanceof ApiError && reason.status>=400 && reason.status<500 &&
         !(options.durableRequest && reason.status===408)){
        pending.current=null;persist();setUncertain(false);
        if(options.onRefused){options.onRefused(reason);return null;}
      }else setUncertain(true);
      setError(friendlyError(reason));return null;
    } finally {running.current=false;setBusy(false);}
  }
  function retry<T>():Promise<T|null>{return pending.current?run<T>(pending.current.url,pending.current.body):Promise.resolve(null);}
  function pendingFor(url:string):Readonly<CommandBody>|null {
    return uncertain&&pending.current?.url===url?pending.current.body:null;
  }
  return {run,retry,busy,error,uncertain,pendingFor};
}
export function LoadNotice({error,reload}:{error:string;reload:()=>void}) {
  return error ? <div className="note note-error" role="alert">{error} <button className="btn btn-secondary btn-sm" onClick={reload}>Повторити читання</button></div> : <p role="status">Завантажуємо дані…</p>;
}
export function CommandNotice({command,onRetry}:{command:ReturnType<typeof useCommand>;onRetry?:()=>void}) {
  return command.error ? <p className="note note-error" role="alert">{command.error}{command.uncertain&&onRetry&&<button className="btn btn-secondary btn-sm" disabled={command.busy} onClick={onRetry}>Повторити незавершений запит</button>}</p> : null;
}
export function panelWidth(value: unknown):number {
  const number=Number(value); return Number.isFinite(number) && number >=32 && number <=48 ? number : 36;
}
export function ReviewLayout({children}:{children:ReactNode}) {
  const [width,setWidth] = useState(() => panelWidth(readLocal('cabinet.panelWidth')));
  return <div className="review-layout" style={{'--panel-width':`${width}%`} as React.CSSProperties}>
    {children}
    <label className="panel-resize">Ширина панелі <input aria-label="Ширина панелі" type="range" min="32" max="48" step="1" value={width}
      onChange={event => { const next=panelWidth(event.target.value);setWidth(next);writeLocal('cabinet.panelWidth',String(next)); }} /><output>{width}%</output></label>
  </div>;
}

// Initial session establishes the same API protection used by existing command screens.
export function SessionGate({children}:{children:ReactNode}) {
  const [ready,setReady]=useState(false); const [error,setError]=useState(''); const [attempt,setAttempt]=useState(0);
  useEffect(() => {let active=true; operatorApi.connect().then(()=>{if(active)setReady(true);}).catch(reason=>{if(active)setError(friendlyError(reason));});return()=>{active=false;};},[attempt]);
  return ready ? children : <div className="page"><h1>Кабінет оператора</h1><LoadNotice error={error} reload={()=>{setError('');setAttempt(n=>n+1);}} /></div>;
}
