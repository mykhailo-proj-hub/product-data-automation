import { createContext, useContext } from 'react';
import { OperatorApi } from './api';
import { DEMO_PROJECT_ID, DemoReviewSource } from './review/demoSource';
import { HttpReviewSource } from './review/httpSource';
import type { ReviewSource } from './review/types';

export const operatorApi = new OperatorApi();
const demo = new DemoReviewSource();
const http = new HttpReviewSource(operatorApi);

// The demo project runs on in-browser data until the server read models exist (001 T021 = 002 T008).
export function reviewSourceFor(projectId: string): ReviewSource {
  return projectId === DEMO_PROJECT_ID ? demo : http;
}

// Screens report the project's display name to the top bar.
export const ProjectTitleContext = createContext<(title: string | undefined) => void>(() => {});
export const useSetProjectTitle = () => useContext(ProjectTitleContext);
export const ReviewResultBlockContext = createContext<(message: string | undefined) => void>(() => {});
