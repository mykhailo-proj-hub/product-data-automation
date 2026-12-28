import { describe, expect, test } from 'vitest';
import projectsSource from './screens/Placeholders.tsx?raw';
import settingsSource from './screens/Settings.tsx?raw';
import resultSource from './screens/Result.tsx?raw';
import { renderToStaticMarkup } from 'react-dom/server';
import { createElement } from 'react';
import { panelWidth } from './components/CabinetData';
import { projectStartMode } from './screens/Placeholders';
import { ResultSummary } from './screens/Result';

describe('cabinet flow contracts',()=>{
 test('panel width accepts only the persisted 32–48 percent interval',()=>{
   expect([32,36,48].map(panelWidth)).toEqual([32,36,48]);
   for(const value of [null,'bad',0,31,49,Infinity])expect(panelWidth(value)).toBe(36);
 });
 test('writeback receipt keeps conflicts at their row and column',()=>{
   const html=renderToStaticMarkup(createElement(ResultSummary,{receipt:{status:'VERIFIED',written:12,conflicts:[{row:7,column:'Weight',current:'2.1',planned:'2.10'}],blocked:null,changedAfterWrite:[],receiptRef:'test'}}));
   expect(html).toContain('Записано: 12'); expect(html).toContain('Конфліктів: 1');
   expect(html).toContain('class="cell-conflict">Weight'); expect(html).toContain('<td>7</td>');
   expect(html).toContain('2.10'); expect(html).toContain('2.1');
 });
 test('primary screen Ukrainian copy contains no service terms from SC-004',()=>{
   for(const source of [projectsSource,settingsSource,resultSource]){
     const text=[...source.matchAll(/>([^<>{}\n]*[А-Яа-яІіЇїЄєҐґ][^<>{}\n]*)</g)].map(m=>m[1]).join(' ') + [...source.matchAll(/(['"])([^'"<>{}\n]*[А-Яа-яІіЇїЄєҐґ][^'"<>{}\n]*)\1/g)].map(m=>m[2]).join(' ');
     expect(text).not.toMatch(/знімок|runtime|хеш|версія правил|revision|snapshot/i);
   }
 });
});

test('only explicit server modes select a start transport',()=>{expect(projectStartMode('M01')).toBe('M01');expect(projectStartMode('LEGACY')).toBe('LEGACY');for(const mode of [undefined,null,'UNKNOWN','legacy',false,{}])expect(projectStartMode(mode)).toBeNull();});
