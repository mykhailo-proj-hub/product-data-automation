import { StrictMode, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './styles/tokens.css';
import './styles/app.css';
import { ProjectParts } from './components/ProjectParts';
import { ReviewLayout, SessionGate } from './components/CabinetData';
import { AppShell } from './components/AppShell';
import { ToastProvider } from './components/Toast';
import { useRoute } from './router';
import { KitScreen } from './screens/Kit';
import { ReviewScreen } from './screens/Review';
import { ProjectTitleContext, ReviewResultBlockContext } from './services';
import { NewProjectScreen, NotFoundScreen, ProjectTabScreen, ProjectsScreen } from './screens/Placeholders';

function App() {
  const route = useRoute();
  const [projectTitle, setProjectTitle] = useState<string | undefined>();
  const [reviewResultBlock, setReviewResultBlock] = useState<string | undefined>();
  let screen;
  switch (route.name) {
    case 'projects': screen = <ProjectsScreen />; break;
    case 'new': screen = <NewProjectScreen key={route.projectId ?? ''} projectId={route.projectId} />; break;
    case 'project':
      screen = <ProjectParts key={route.projectId} route={route}>{route.tab==='review'
        ? <ReviewLayout><ReviewScreen projectId={route.projectId}/></ReviewLayout>
        : <ProjectTabScreen tab={route.tab} projectId={route.projectId}/>}</ProjectParts>;
      break;
    case 'kit': screen = <KitScreen />; break;
    case 'notFound': screen = <NotFoundScreen />; break;
  }
  return (
    <ProjectTitleContext.Provider value={setProjectTitle}>
      <ReviewResultBlockContext.Provider value={setReviewResultBlock}>
        <AppShell route={route} projectName={route.name === 'project' ? projectTitle : undefined} reviewResultBlock={reviewResultBlock}>{screen}</AppShell>
      </ReviewResultBlockContext.Provider>
    </ProjectTitleContext.Provider>
  );
}

const root = document.getElementById('root');
if (!root) throw new Error('Missing #root element');
createRoot(root).render(
  <StrictMode>
    <ToastProvider>
      <SessionGate><App /></SessionGate>
    </ToastProvider>
  </StrictMode>,
);
