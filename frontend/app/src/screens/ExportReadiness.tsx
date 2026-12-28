import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { operatorApi } from '../services';
import { CommandNotice, useCommand } from '../components/CabinetData';
import { Details } from '../components/Details';
import { exportIssueLabel } from './exportIssues';

interface PreviewCell { columnIndex: number; header: string; value: string | number | boolean | null }
interface PreviewRow { rowId: string; sourceRow: number; partNumber: string; cells: PreviewCell[] }
interface ExportIssue { code: string; rowId?: string; field?: string; sourceRow?: number | null }
interface ExportCheck {
  checkedRunId: string;
  status: 'ELIGIBLE' | 'BLOCKED';
  readyForExport: boolean;
  planToken?: string;
  code?: string;
  issues?: ExportIssue[];
  leftEmptyRowCount?: number;
  preview?: { rows: PreviewRow[] };
}
interface PackageReceipt { runId: string; status: string; planToken: string; filename: string; downloadUrl: string }

const hash = (value: unknown): value is string => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const empty = (value: PreviewCell['value']) => value === '' || value === null;
interface ExportReadinessProps {
  runId: string;
  previousToken?: string;
  onIntent?: (value: {runId: string; planToken: string} | null) => void;
}

export function ExportReadiness({runId, previousToken, onIntent}: ExportReadinessProps) {
  const endpoint = `/v1/operator/runs/${encodeURIComponent(runId)}/export-packages`;
  const command = useCommand(`${runId}:export`, {
    validateResponse: (result, saved) => {
      if (!result || typeof result !== 'object') return false;
      const receipt = result as Partial<PackageReceipt>;
      const token = saved.body.expected_plan_token;
      return hash(token) && receipt.runId === runId && receipt.status === 'PACKAGE_CURRENT'
        && receipt.planToken === token && receipt.filename === `products-${token}.zip`
        && receipt.downloadUrl === `${endpoint}/${token}/download`;
    },
  });
  const [check, setCheck] = useState<ExportCheck | null>(null);
  const [selectedRow, setSelectedRow] = useState(0);
  const [confirmed, setConfirmed] = useState(false);
  const [download, setDownload] = useState<PackageReceipt | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState('');
  const read = useRef<AbortController | null>(null);
  // Only a remount after background catalogue validation may resume a checked plan.
  // Defer until the effect survives setup/cleanup. Toggling the box never starts a read.
  const [resumeToken] = useState(previousToken);
  useLayoutEffect(() => {
    let active = true;
    if (resumeToken) queueMicrotask(() => { if (active) void verify(resumeToken); });
    return () => { active = false; read.current?.abort(); };
  }, [resumeToken]);
  useEffect(() => {
    if (command.error && !command.uncertain && !command.busy) {
      onIntent?.(null);
      setCheck(null);
      setConfirmed(false);
      setDownload(null);
    }
  }, [command.error, command.uncertain, command.busy, onIntent]);

  function confirm(checked: boolean, token?: string) {
    setConfirmed(checked);
    onIntent?.(checked && hash(token) ? {runId, planToken: token} : null);
  }

  function eligiblePlan(result: ExportCheck | null) {
    // Only the legacy single-run screen supports a check without an issues list.
    return result?.status === 'ELIGIBLE' && result.readyForExport === true && hash(result.planToken)
      && ((!onIntent && result.issues === undefined) || (Array.isArray(result.issues) && result.issues.length === 0));
  }

  async function verify(previous?: string) {
    if (read.current) return;
    if (command.busy || command.uncertain) { onIntent?.(null); return; }
    // A newer background refresh can cancel this one. It must start its own check.
    if (!previous) onIntent?.(null);
    const controller = new AbortController();
    read.current = controller;
    setChecking(true);
    setCheck(null);
    setSelectedRow(0);
    setConfirmed(false);
    setDownload(null);
    setError('');
    try {
      const result = await operatorApi.get<ExportCheck>(`/v1/exports/${encodeURIComponent(runId)}/check`, controller.signal);
      if (result.checkedRunId !== runId || !['ELIGIBLE', 'BLOCKED'].includes(result.status)) throw new Error('Unbound check');
      if (controller.signal.aborted) return;
      setCheck(result);
      if (previous) confirm(eligiblePlan(result) && previous === result.planToken, previous);
    } catch {
      if (!controller.signal.aborted) {
        onIntent?.(null);
        setError('Не вдалося підтвердити готовність цієї версії. Повторіть перевірку.');
      }
    } finally {
      read.current = null;
      if (!controller.signal.aborted) setChecking(false);
    }
  }
  const issues = Array.isArray(check?.issues) ? check.issues.filter(issue => typeof issue?.code === 'string') : [];
  const rows = check?.preview?.rows ?? [];
  const row = rows[selectedRow];
  const eligible = eligiblePlan(check);

  async function createPackage() {
    if (!eligible || !confirmed || !check?.planToken || command.uncertain || checking) return;
    onIntent?.(null);
    setDownload(await command.run<PackageReceipt>(endpoint, {expected_plan_token:check.planToken, confirmed:true}));
  }

  return <div className="cabinet-form">
    <button type="button" className="btn btn-secondary" disabled={checking || command.busy || command.uncertain}
      onClick={()=>void verify()}>Перевірити готовність експорту</button>
    {checking && <p role="status">Перевіряємо погодження й файли…</p>}
    {error && <p role="alert" className="note note-error">{error}</p>}
    {check && <>
      <p role="status">{eligible ? 'Експорт готовий.' : 'Експорт заблоковано. Пакет недоступний.'}</p>
      {check.code && <p className="note">{exportIssueLabel(check.code)}</p>}
      {issues.length > 0 && <ul aria-label="Блокери експорту">{issues.map((issue,index) => (
        <li key={index}>{[rows.find(row=>row.rowId===issue.rowId)?.partNumber || issue.rowId || (issue.sourceRow ? `Рядок ${issue.sourceRow}` : ''), issue.field, exportIssueLabel(issue.code)].filter(Boolean).join(' · ')}</li>
      ))}</ul>}
      <Details items={[...new Set([check.code, ...issues.map(issue=>issue.code)].filter((code):code is string=>Boolean(code)))]
        .map((code,index)=>[`Код ${index+1}`,code])} />
      {rows.length > 0 && <>
        <p>Рядків у перегляді: {rows.length} · Порожніх клітинок: {rows.reduce((sum,row)=>sum+row.cells.filter(cell=>empty(cell.value)).length,0)}.</p>
        <label>Товар у кінцевій таблиці<select value={selectedRow} onChange={event=>setSelectedRow(Number(event.target.value))}>
          {rows.map((row,index)=><option key={row.rowId} value={index}>{row.partNumber} · рядок {row.sourceRow}</option>)}
        </select></label>
        {row && <table className="settings-table" aria-label="Перегляд кінцевого рядка"><thead><tr><th>Колонка</th><th>Значення</th></tr></thead>
          <tbody>{row.cells.map(cell=><tr key={cell.columnIndex}><th scope="row">{cell.header}</th>
            <td>{empty(cell.value) ? <span className="subtle">Порожньо</span> : String(cell.value)}</td></tr>)}</tbody></table>}
      </>}
      {Boolean(check.leftEmptyRowCount) && <p>Рядків залишено порожніми: {check.leftEmptyRowCount}.</p>}
      {eligible && <>
        <label className="export-confirm"><input type="checkbox" checked={confirmed} disabled={command.busy || command.uncertain}
          onChange={event=>confirm(event.target.checked, check.planToken)}/>Я переглянув кінцевий результат і підтверджую створення ZIP.</label>
        <button type="button" className="btn btn-secondary" disabled={!confirmed || command.busy || command.uncertain}
          onClick={()=>void createPackage()}>Створити ZIP для завантаження</button>
      </>}
    </>}
    {download && <a className="btn btn-primary" href={download.downloadUrl} download={download.filename}>Завантажити ZIP</a>}
    <CommandNotice command={command} onRetry={()=>void command.retry<PackageReceipt>().then(setDownload)}/>
  </div>;
}
