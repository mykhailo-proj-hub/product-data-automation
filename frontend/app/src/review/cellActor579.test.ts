import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect,it } from 'vitest';
import { SidePanel } from '../components/SidePanel';
import type { CellDetail } from './types';

it('renders server-bound agent approval and queue reason as plain details without new controls',()=>{
 const detail:CellDetail={cell:{rowId:'r',part:'SKU',sourceRow:2,field:'Name',display:'Reviewed name',state:'done',revision:'v'},
  note:null,candidates:[],actions:[],details:[['Погодження агента','Reviewed name — схвалено агентом · local <worker>'],
   ['Огляд агентом','Потрібна перевірка · queue-worker\nПеревірте <точний доказ>.']]};
 const html=renderToStaticMarkup(createElement(SidePanel,{detail,loading:false,error:null,demo:false,busy:false,draft:null,
  onDraft:()=>{},onAction:()=>{},onClose:()=>{}}));
 expect(html).toContain('схвалено агентом');expect(html).toContain('local &lt;worker&gt;');
 expect(html).toContain('Перевірте &lt;точний доказ&gt;.');expect(html).not.toContain('<точний доказ>');
 expect(html).not.toContain('>Погодити<');expect(html).not.toContain('>Зберегти<');
});
