import { expect, test } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { EXPORT_ISSUES, exportIssueLabel } from './exportIssues';
import { WriteLimits } from './Result';

test('known refusals tell a person what to do and never show the code',()=>{
 expect(EXPORT_ISSUES.size).toBeGreaterThan(60);
 for(const [code,text] of EXPORT_ISSUES){expect(exportIssueLabel(code)).toBe(text);expect(text).not.toMatch(/[A-Z]{3,}_/);}
 for(const code of ['toString','__proto__','NEW_CODE'])expect(exportIssueLabel(code)).toContain('код із подробиць');
});
test('fields left out of Google and a closed ZIP are named before the write',()=>{
 const html=renderToStaticMarkup(WriteLimits({zipOnly:{'Box Qty':3,Brand:0},packaged:{reason:'UNSAFE_CSV_CELL',cells:[{sourceRow:7,field:'Vendor'},{sourceRow:null,field:'=Header'}]}}));
 expect(html).toContain('Box Qty (3)');expect(html).not.toContain('Brand');expect(html).toContain('рядок 7, Vendor; заголовок, =Header');
 expect(renderToStaticMarkup(WriteLimits({}))).toBe('');
});
