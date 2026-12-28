import { useEffect, useState } from 'react';
import { newIdempotencyKey } from '../api';
import { CollectionStart } from '../components/ProjectPreparation';
import { EmptyState } from '../components/EmptyState';
import { CommandNotice, LoadNotice, useCommand, useLoad } from '../components/CabinetData';
import { routeHref } from '../router';
import { operatorApi } from '../services';
import { PROJECT_LIST_URL, awaitsSettings, parseProjectListing } from './projectListing';
import type { Project } from './projectListing';
export type { Project } from './projectListing';
import { SettingsScreen } from './Settings';
import { mappingAdvice } from './intakeSummary';
import { IntakeContextSummary } from './IntakeContextSummary';
import { ResultScreen } from './Result';
import type { ProjectTab } from '../router';


export interface Activity {adapterRunId:number;projectId?:string;runId?:string;status:string;rowCounts?:Record<string,number>;}
interface Intake {projectId:string;snapshot:{snapshotId:string;source:{title:string};counts:{productRows:number;physicalColumns:number};duplicateCount:number;structuralReady:boolean;issues?:unknown;issueCount?:number;}}
const href=(projectId:string,tab:ProjectTab='review')=>routeHref({name:'project',projectId,tab});
export const STATUS:Record<string,string>={QUEUED:'У черзі',RUNNING:'Шукаємо дані',SUCCEEDED:'Оброблено',WAITING_FOR_APPROVAL:'Очікує перевірки',FAILED:'Потрібна увага',CANCELLED:'Скасовано'};

function useProjectListing(){
  const loaded=useLoad<unknown>(PROJECT_LIST_URL);
  let data:Project[]|null=null,listingIncomplete=false,error=loaded.error;
  if(loaded.data!==null){
    try {const listing=parseProjectListing(loaded.data);data=listing.projects;listingIncomplete=listing.listingIncomplete;}
    catch {error='Не вдалося прочитати список проєктів. Оновіть його.';}
  }
  return {data,listingIncomplete,error,reload:loaded.reload};
}
function ListingNotice({incomplete}:{incomplete:boolean}){
  return incomplete?<p className="note" role="status">Список може бути неповним — оновіть сторінку</p>:null;
}
const home=(project:Project)=>href(project.projectId,awaitsSettings(project)?'settings':'review');
export function ProjectsScreen() {
  const projects=useProjectListing();
  return <div className="page cabinet-page"><div className="page-heading"><h1>Проєкти</h1><button className="btn btn-secondary" onClick={projects.reload}>Оновити</button><a className="btn btn-primary" href={routeHref({name:'new'})}>Новий проєкт</a></div>
    <ListingNotice incomplete={projects.listingIncomplete}/><p className="subtle">Підготуйте таблицю, перевірте знайдені дані та створіть результат.</p>
    {!projects.data ? <LoadNotice error={projects.error} reload={projects.reload}/> : projects.data.length ? <div className="project-list">{projects.data.map(project=><article className="cabinet-card project-item" key={project.projectId}><div><h2 id={`project-${project.projectId}`}><a href={home(project)}>{project.projectName?.trim() || project.projectId}</a></h2><p>{project.manufacturer || 'Виробника ще не визначено'}</p></div><span>Товарів: {project.validatedRowCount ?? 0}</span><span className="pill pill-auto">{awaitsSettings(project)?'Таблицю прочитано':project.collectionMode==='M01'?'Підготовка збору':project.collectionMode==='LEGACY'?(project.ready?'Готовий до початку':'Потрібні налаштування'):'Стан запуску недоступний'}</span><a className="btn btn-secondary" href={home(project)} aria-describedby={`project-${project.projectId}`}>Відкрити</a></article>)}</div> : projects.listingIncomplete?null:<EmptyState title="Проєктів поки немає">Додайте посилання на товарну таблицю, щоб почати.</EmptyState>}
    <a href={href('demo')}>Демонстраційний проєкт</a>
  </div>;
}

function storedIntake():Intake|null {
  try {return JSON.parse(sessionStorage.getItem('cabinet.newProject')||'null') as Intake|null;} catch {return null;}
}
function storedPreparedId():string {
  try {return sessionStorage.getItem('cabinet.launchProject')||'';} catch {return '';}
}
export function projectStartMode(value:unknown):'M01'|'LEGACY'|null {
  return value==='M01'||value==='LEGACY'?value:null;
}
function UnknownProjectStart() {
  return <><button className="btn btn-primary" disabled>Почати</button><p className="note" role="status">Не вдалося визначити спосіб початку цього проєкту. Оновіть список проєктів або зверніться до адміністратора.</p></>;
}
export function NewProjectScreen({projectId}:{projectId?:string|undefined}) {
  const [reference,setReference]=useState('');
  const [selectedProject,setSelectedProject]=useState('');
  const command=useCommand('new-project');
  const launch=command.pendingFor('/v1/operator/launch');
  const launchId=typeof launch?.projectId==='string'?launch.projectId:undefined;
  const [preparedId,setPreparedId]=useState(()=>projectId??launchId??storedPreparedId());
  const [capture,setIntake]=useState<Intake|null>(storedIntake);
  const [prepareSummary,setPrepareSummary]=useState(false);
  const [started,setStarted]=useState<Activity|null>(null);
  const [count,setCount]=useState(1);
  const projects=useProjectListing();
  const prepared=projects.data?.find(project=>project.projectId===preparedId);
  // The settings link names the project. A stored capture can only add details to that same listed intake.
  const showCapture=(!projectId&&!launchId)||(prepared?.collectionMode==='M01'&&capture?.projectId===preparedId);
  const intake=showCapture?capture:null;
  const differentLaunch=command.uncertain&&launchId!==preparedId;
  const launchCount=typeof launch?.maxRows==='number'?launch.maxRows:count;
  useEffect(()=>{
    if(!started)return;
    let active=true;
    const timer=setInterval(()=>{
      operatorApi.get<Activity>(`/v1/operator/runtime/${started.adapterRunId}`).then(value=>{if(active)setStarted(value);}).catch(()=>{});
    },2000);
    return()=>{active=false;clearInterval(timer);};
  },[started?.adapterRunId]);
  function reset(){
    if(projectId){window.location.hash=routeHref({name:'projects'});return;}
    setIntake(null);setPrepareSummary(false);setPreparedId('');setSelectedProject('');
    try {sessionStorage.removeItem('cabinet.newProject');sessionStorage.removeItem('cabinet.launchProject');}catch{}
  }
  async function summarize(event:React.FormEvent){
    event.preventDefault();
    if(selectedProject){
      setPreparedId(selectedProject);
      try {sessionStorage.setItem('cabinet.launchProject',selectedProject);}catch{}
      return;
    }
    const result=await command.run<Intake>('/v1/operator/intake',{reference:reference.trim(),headerRow:1,requestId:newIdempotencyKey()});
    if(result){setPrepareSummary(true);setIntake(result);try{sessionStorage.setItem('cabinet.newProject',JSON.stringify(result));}catch{}}
  }
  if(started){
    const counts=started.rowCounts||{};
    const failed=counts.FAILED??counts.failed??0;
    const processed=(counts.SUCCEEDED??counts.succeeded??0)+failed+(counts.CANCELLED??counts.cancelled??0);
    const total=Object.values(counts).reduce((sum,value)=>sum+value,0)||count;
    return <div className="page cabinet-page"><h1>Пошук даних</h1><section className="cabinet-card"><h2>{STATUS[started.status]||'Перевіряємо стан'}</h2><p role="status" className="collection-progress">Опрацьовано {processed} з {total}</p>{failed>0&&<p>Завершено з помилкою: {failed}</p>}<progress value={processed} max={Math.max(total,1)}/><a className="btn btn-primary" href={href(started.projectId||preparedId)}>Відкрити проєкт</a></section></div>;
  }
  return <div className="page cabinet-page"><div className="page-heading"><h1>{projectId?'Зведення проєкту':'Новий проєкт'}</h1><button className="btn btn-secondary" onClick={projects.reload}>Оновити</button></div><ListingNotice incomplete={projects.listingIncomplete}/>
    {!intake&&!preparedId?<form className="cabinet-card cabinet-form" onSubmit={summarize}>
      <label>Підготовлений проєкт<select aria-label="Підготовлений проєкт" value={selectedProject} disabled={command.busy||command.uncertain} onChange={event=>setSelectedProject(event.target.value)}><option value="">Створити за новим посиланням</option>{projects.data?.map(project=><option key={project.projectId} value={project.projectId}>{project.projectId} · {project.manufacturer}</option>)}</select></label>
      {!selectedProject&&<><label htmlFor="sheet-reference">Посилання на таблицю</label><input id="sheet-reference" type="url" required value={reference} disabled={command.busy||command.uncertain} onChange={event=>setReference(event.target.value)}/><p className="subtle">Читання таблиці не змінює її вміст.</p></>}
      <button className="btn btn-primary" disabled={command.busy}>{command.busy?'Читаємо…':command.uncertain?'Повторити той самий запит':'Переглянути зведення'}</button>
    </form>:intake?<section className="cabinet-card cabinet-form"><h2>Зведення перед початком</h2>
      <dl className="summary-list"><dt>Таблиця</dt><dd>{intake.snapshot.source.title}</dd><dt>Рядків із даними</dt><dd data-summary="quantity">{intake.snapshot.counts.productRows}</dd><dt>Колонки</dt><dd>{intake.snapshot.counts.physicalColumns}</dd><dt>Повтори</dt><dd>{intake.snapshot.duplicateCount}</dd></dl>
      <IntakeContextSummary key={intake.projectId+':'+intake.snapshot.snapshotId} capture={intake} prepare={prepareSummary}
        afterSummary={isReady=><>
          <a href={href(intake.projectId,'settings')}>Перевірити контекст і колонки</a>
          {isReady||(!projectId&&intake.snapshot.structuralReady)?<CollectionStart projectId={intake.projectId}/>:!intake.snapshot.structuralReady&&<p className="note">{mappingAdvice(intake.snapshot.issues,intake.snapshot.issueCount)??'Спочатку виправте структуру вхідної таблиці та прочитайте її знову.'}</p>}
        </>}/>
      <button className="btn btn-ghost" disabled={command.busy||command.uncertain} onClick={reset}>Інший проєкт</button>
    </section>:<section className="cabinet-card cabinet-form"><h2>Зведення перед початком</h2>
      {!projects.data?<><LoadNotice error={projects.error} reload={projects.reload}/>{projects.error&&<UnknownProjectStart/>}</>:prepared?<><p>{prepared.projectId} · {prepared.manufacturer}</p>{prepared.collectionMode==='LEGACY'?<><p>Перевірених товарів: {prepared.validatedRowCount??0}</p><p className="subtle">Використовуємо раніше підготовлені дані цього проєкту.</p></>:prepared.collectionMode==='M01'?<>
        <p className="subtle">{awaitsSettings(prepared)?'Таблицю вже прочитано. Підготуйте налаштування проєкту.':'Використовуємо поточну підготовку товарів цього проєкту.'}</p>
        <a href={href(prepared.projectId,'settings')}>Перевірити контекст і колонки</a>
      </>:null}
      {awaitsSettings(prepared)?<section className="cabinet-form"><h2>Початок пошуку</h2>
        <button className="btn btn-primary" disabled aria-disabled="true">Почати</button>
      </section>:projectStartMode(prepared.collectionMode)==='M01'?<CollectionStart projectId={prepared.projectId}/>:projectStartMode(prepared.collectionMode)==='LEGACY'?
      differentLaunch?<p className="note">Є незавершений запит для інших даних. <a href={routeHref(launchId?{name:'new',projectId:launchId}:{name:'new'})}>Повернутися до нього</a></p>:<>
      <label htmlFor="start-count">Товарів у цьому запуску</label><input id="start-count" type="number" min="1" max={prepared.maxRows||1} value={launchCount} disabled={command.busy||command.uncertain} onChange={event=>setCount(Number(event.target.value))}/>
      <button className="btn btn-primary" aria-disabled={!prepared.ready||undefined} disabled={command.busy} onClick={async()=>{if(prepared.collectionMode!=='LEGACY'||!prepared.ready)return;const result=await command.run<Activity>('/v1/operator/launch',{projectId:prepared.projectId,maxRows:count,requestId:newIdempotencyKey()});if(result)setStarted({...result,projectId:prepared.projectId});}}>{command.uncertain?'Повторити той самий запит':'Почати'}</button>
      {!prepared.ready&&<p className="note">Для цього проєкту ще немає підготовлених товарів. Перевірте вхідні дані.</p>}</>:<UnknownProjectStart/>}</>:<p className="note">Підготовлений проєкт більше недоступний. Виберіть інший.</p>}
      <button className="btn btn-ghost" disabled={command.busy||command.uncertain} onClick={reset}>Інший проєкт</button>
    </section>}
    <CommandNotice command={command}/>
  </div>;
}
export function HistoryScreen({projectId}:{projectId:string}) {
  const activity=useLoad<Activity[]>('/v1/operator/activity');
  const items=activity.data?.filter(item=>item.projectId===projectId);
  const historyError=activity.error&&![401,403].includes(activity.status)?'Не вдалося прочитати збережену історію. Сервер або сховище історії недоступні. Спробуйте оновити сторінку.':activity.error;
  return <div className="page cabinet-page"><div className="page-heading"><h1>Історія</h1><button className="btn btn-secondary" onClick={activity.reload}>Оновити</button></div>{!items?<LoadNotice error={historyError} reload={activity.reload}/>:items.length?<ol className="history-list">{items.map(item=><li className="cabinet-card" key={item.adapterRunId}><h2>{STATUS[item.status] || 'Стан перевіряється'}</h2><p>Оброблено {item.rowCounts?.SUCCEEDED ?? item.rowCounts?.succeeded ?? 0} товарів</p><a href={href(projectId)}>Перейти до товарів</a></li>)}</ol>:<EmptyState title="Дій поки немає">Тут з’являться запуски цього проєкту.</EmptyState>}</div>;
}
export function ProjectTabScreen({tab,projectId}:{tab:ProjectTab;projectId:string}) {
  if(tab==='settings')return <SettingsScreen projectId={projectId}/>;
  if(tab==='result')return <ResultScreen projectId={projectId}/>;
  return <HistoryScreen projectId={projectId}/>;
}
export function NotFoundScreen(){return <div className="page"><h1>Сторінку не знайдено</h1><a href={routeHref({name:'projects'})}>До проєктів</a></div>;}
