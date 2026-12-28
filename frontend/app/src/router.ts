import { useEffect, useState } from 'react';

// Hash routes (plan.md "Structure Decision"): nginx serves one page at /operator.
export type ProjectTab = 'review' | 'result' | 'settings' | 'history';

export type Route =
  | { name: 'projects' }
  | { name: 'new'; projectId?: string }
  | { name: 'project'; projectId: string; tab: ProjectTab; runtimeRunId?: string }
  | { name: 'kit' }
  | { name: 'notFound' };

const TABS: readonly ProjectTab[] = ['review', 'result', 'settings', 'history'];
const PROJECT_ID = /^[\w.-]{1,128}$/;

export function parseRoute(hash: string): Route {
  const raw=hash.replace(/^#/, '');
  if(/%(?![0-9a-f]{2})/i.test(raw))return {name:'notFound'};
  const [path='',query,...extra]=raw.split('?');
  if(extra.length)return {name:'notFound'};
  try{decodeURIComponent(query??'');}catch{return {name:'notFound'};}
  const params=new URLSearchParams(query);
  const ids=params.getAll('runtimeRunId');
  if(ids.length>1||ids.some(id=>!id))return {name:'notFound'};
  const runtimeRunId=ids[0];
  const selection=runtimeRunId===undefined?{}:{runtimeRunId};
  const parts = path.split('/').filter(Boolean);
  if (parts.length === 0) return { name: 'projects' };
  const [head, id, tab, ...rest] = parts;
  if (head === 'new' && parts.length === 1) {
    const projects = params.getAll('projectId');
    if (!projects.length) return { name: 'new' };
    const [projectId] = projects;
    if (projects.length !== 1 || !projectId || !PROJECT_ID.test(projectId)
        || projectId === '.' || projectId === '..' || runtimeRunId !== undefined) return { name: 'notFound' };
    return { name: 'new', projectId };
  }
  if (head === 'kit' && parts.length === 1) return { name: 'kit' };
  if (head === 'p' && id !== undefined && rest.length === 0) {
    let projectId:string;try{projectId=decodeURIComponent(id);}catch{return {name:'notFound'};}
    if (!PROJECT_ID.test(projectId)) return { name: 'notFound' };
    if (tab === undefined) return { name: 'project', projectId, tab: 'review', ...selection };
    if ((TABS as readonly string[]).includes(tab)) return { name: 'project', projectId, tab: tab as ProjectTab, ...selection };
  }
  return { name: 'notFound' };
}

export function routeHref(route: Route): string {
  switch (route.name) {
    case 'projects': return '#/';
    case 'new': return route.projectId === undefined ? '#/new' : '#/new?' + new URLSearchParams({projectId: route.projectId});
    case 'kit': return '#/kit';
    case 'project': return `#/p/${encodeURIComponent(route.projectId)}${route.tab === 'review' ? '' : `/${route.tab}`}${route.runtimeRunId===undefined?'':'?'+new URLSearchParams({runtimeRunId:route.runtimeRunId})}`;
    case 'notFound': return '#/';
  }
}

export const TAB_LABELS: ReadonlyArray<readonly [ProjectTab, string]> = [
  ['review', 'Перевірка'],
  ['result', 'Результат'],
  ['settings', 'Налаштування'],
  ['history', 'Історія'],
];

// Browser tab title: the page first, then the project (WCAG 2.4.2).
export function routeTitle(route: Route, projectName?: string): string {
  const app = 'Кабінет оператора';
  switch (route.name) {
    case 'projects': return `Проєкти · ${app}`;
    case 'new': return `Новий проєкт · ${app}`;
    case 'kit': return `Зразок компонентів · ${app}`;
    case 'notFound': return `Сторінку не знайдено · ${app}`;
    case 'project': return `${TAB_LABELS.find(([tab]) => tab === route.tab)![1]} · ${projectName ?? route.projectId} · ${app}`;
  }
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const update = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, []);
  return route;
}
