export interface DecisionAttribution {action:string;actorKind?:string;actorId?:string;carriedFrom?:{runId:string};}

export function agentApprovalLabel(event:DecisionAttribution|undefined):string {
 if(event?.carriedFrom){
  const actor=event.actorKind==='AI_AGENT'?'агентом':event.actorKind==='HUMAN'?'людиною':'';
  const verdict=event.action==='REJECT'?'Відхилено':'Схвалено';
  return (actor?verdict+' '+actor+' · перенесено з ':'Перенесено з ')+event.carriedFrom.runId+(event.actorId?' · '+event.actorId:'');
 }
 if(event?.action!=='APPROVE'||event.actorKind!=='AI_AGENT')return '';
 return 'схвалено агентом'+(typeof event.actorId==='string'&&event.actorId?' · '+event.actorId:'');
}
