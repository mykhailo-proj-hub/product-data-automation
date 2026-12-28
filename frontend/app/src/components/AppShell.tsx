import { useEffect, type ReactNode } from 'react';
import { routeHref, routeTitle, TAB_LABELS, type Route } from '../router';
import { useTheme, type ThemePreference } from '../theme';
import { Icon, type IconName } from './Icon';

const THEMES: Array<[ThemePreference, string, IconName]> = [
  ['light', 'Світла', 'sun'],
  ['dark', 'Темна', 'moon'],
  ['system', 'Як у системі', 'system'],
];

function ThemeSwitch() {
  const [preference, choose] = useTheme();
  return (
    <div className="seg" role="group" aria-label="Тема">
      {THEMES.map(([value, label, icon]) => (
        <button key={value} type="button" aria-pressed={preference === value} onClick={() => choose(value)}>
          <Icon name={icon} />
          {label}
        </button>
      ))}
    </div>
  );
}

export function AppShell({ route, projectName, reviewResultBlock, children }: {
  route: Route; projectName?: string; reviewResultBlock?: string; children: ReactNode;
}) {
  const project = route.name === 'project' ? route : null;
  const title = routeTitle(route, projectName);
  useEffect(() => { document.title = title; }, [title]);
  return (
    <div className="shell">
      <header className="top">
        {/* Focus moves in code: changing the hash would leave the current route (router.ts). */}
        <a className="skip" href="#main"
          onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>
          Перейти до вмісту
        </a>
        <a className="brand" href={routeHref({ name: 'projects' })}>
          <span className="brand-mark"><Icon name="table" size={16} /></span>
          <span className="brand-text">
            <span className="brand-name" title={project ? projectName ?? project.projectId : undefined}>
              {project ? projectName ?? project.projectId : 'Кабінет оператора'}
            </span>
            <span className="brand-sub">{project ? 'До списку проєктів' : 'Перевірка товарних даних'}</span>
          </span>
        </a>
        {project && (
          <nav className="nav" aria-label="Розділи проєкту">
            {TAB_LABELS.map(([tab, label]) => tab === 'result' && project.tab === 'review' && reviewResultBlock ? (
              <a key={tab} role="link" aria-disabled="true" title={reviewResultBlock}>{label}</a>
            ) : (
              <a key={tab} href={routeHref({ ...project, tab })} aria-current={project.tab === tab ? 'page' : undefined}>
                {label}
              </a>
            ))}
          </nav>
        )}
        <div className="top-end">
          <ThemeSwitch />
        </div>
      </header>
      <main className="content" id="main" tabIndex={-1}>{children}</main>
    </div>
  );
}
