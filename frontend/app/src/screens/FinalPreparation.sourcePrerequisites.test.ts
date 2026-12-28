import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect,it,vi } from 'vitest';
vi.mock('../components/CabinetData',async()=>{
 const actual=await vi.importActual<typeof import('../components/CabinetData')>('../components/CabinetData');
 return {...actual,useLoad:()=>({data:{projectId:'P',runId:'P-runtime',reviewRevision:'a'.repeat(64),rows:[{rowId:'r',partNumber:'SKU-A'}],reviewTargets:{},currentDecisions:{}},error:'',reload:vi.fn()})};
});
import { FinalPreparation } from './FinalPreparation';
it('mounts source review before final choices even when final preparation is not ready',()=>{
 const html=renderToStaticMarkup(createElement(FinalPreparation,{projectId:'P',preparation:{runtimeRunId:'P-runtime',finalVersionRef:null},onChange:()=>{}}));
 expect(html).toContain('Перевірка товару та джерел');
 expect(html.indexOf('Перевірка товару та джерел')).toBeLessThan(html.indexOf('Підготувати фінальну версію'));
});
