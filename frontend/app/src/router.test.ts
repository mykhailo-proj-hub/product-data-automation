import { describe, expect, test } from 'vitest';
import { parseRoute, routeHref, routeTitle, type Route } from './router';

describe('parseRoute', () => {
  test.each<[string, Route]>([
    ['', { name: 'projects' }],
    ['#/', { name: 'projects' }],
    ['#/new', { name: 'new' }],
    ['#/kit', { name: 'kit' }],
    ['#/p/P025', { name: 'project', projectId: 'P025', tab: 'review' }],
    ['#/p/P025/result', { name: 'project', projectId: 'P025', tab: 'result' }],
    ['#/p/P025/settings', { name: 'project', projectId: 'P025', tab: 'settings' }],
    ['#/p/P025/history', { name: 'project', projectId: 'P025', tab: 'history' }],
  ])('%s', (hash, route) => {
    expect(parseRoute(hash)).toEqual(route);
  });

  test.each(['#/p', '#/p/P025/unknown', '#/p/P025/review/extra', '#/p/bad%20id', '#/new/x', '#/legacy-screen'])(
    'unknown or malformed %s is notFound',
    hash => expect(parseRoute(hash)).toEqual({ name: 'notFound' }),
  );
});

test('routeHref round-trips through parseRoute', () => {
  const routes: Route[] = [
    { name: 'projects' }, { name: 'new' }, { name: 'kit' },
    { name: 'project', projectId: 'P025', tab: 'review' },
    { name: 'project', projectId: 'P-2026.11', tab: 'history' },
  ];
  for (const route of routes) expect(parseRoute(routeHref(route))).toEqual(route);
});

test('part query preserves opaque ID and rejects ambiguous encoding',()=>{
 const route:Route={name:'project',projectId:'P',tab:'result',runtimeRunId:'P-runtime-9007199254740993'};
 expect(parseRoute(routeHref(route))).toEqual(route);
 for(const hash of ['#/p/P?runtimeRunId=','#/p/P?runtimeRunId=P-runtime-1&runtimeRunId=P-runtime-2','#/p/%ZZ','#/p/P?runtimeRunId=%ZZ'])expect(parseRoute(hash)).toEqual({name:'notFound'});
});

test('return from settings selects exactly that project, even after reload',()=>{
 const hash='#/new?projectId=m01-01_12';
 expect(parseRoute(hash)).toEqual({name:'new',projectId:'m01-01_12'});
 expect(routeHref(parseRoute(hash))).toBe(hash);
 for(const invalid of ['projectId=','projectId=other&projectId=here','projectId=a%2Fb','projectId=..','projectId=a&runtimeRunId=b']){
  expect(parseRoute('#/new?'+invalid)).toEqual({name:'notFound'});
 }
});

test('every route has its own browser tab title', () => {
  const routes: Route[] = [{ name: 'projects' }, { name: 'new' }, { name: 'kit' }, { name: 'notFound' },
    ...(['review', 'result', 'settings', 'history'] as const).map(tab => ({ name: 'project' as const, projectId: 'p1', tab }))];
  expect(new Set(routes.map(route => routeTitle(route))).size).toBe(routes.length);
  expect(routeTitle({ name: 'project', projectId: 'p1', tab: 'result' }, 'Merrill')).toBe('Результат · Merrill · Кабінет оператора');
});
