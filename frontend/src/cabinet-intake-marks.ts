/** Mark status explains preservation and recovery without granting verification. */
interface CabinetMarkSummary {
  state:string;requirements:Array<Record<string,unknown>>;
  operations?:Array<{operationId:string;state:string;code?:string}>;
  capability?:{state:string;code?:string};complete?:boolean;
}
const CabinetIntakeMarks=(()=>{
  function element<K extends keyof HTMLElementTagNameMap>(tag:K,label:string,cls?:string):HTMLElementTagNameMap[K]{
    const result=document.createElement(tag);result.textContent=label;if(cls)result.className=cls;return result;
  }
  return {render(parent:HTMLElement,marks:CabinetMarkSummary,options:{disabled:boolean;reconcile:(operationIds:string[])=>void}){
    if(marks.state==='NOT_REQUIRED')return;
    const card=element('section','','card stack intake-mark-status');card.append(element('h3','Позначки в таблиці'));
    const operations=marks.operations||[],count=marks.requirements.length;
    if(marks.state==='VERIFIED'&&marks.complete===true)card.append(element('p','Потрібні позначки в Comment записані й перевірені.','notice'));
    else{
      const unknown=operations.filter(operation=>operation.state==='UNKNOWN'||operation.state==='SENT');
      card.append(element('p',unknown.length?'Результат частини записів ще не підтверджено. Новий запис не запускається до перевірки попередньої спроби.':
        operations.length?'Позначки для '+count+' рядків підготовлено. Підтвердження їхнього запису ще немає.':
        'Для '+count+' рядків потрібні позначки повторів у колонці Comment.','notice'));
      if(marks.capability?.state==='UNAVAILABLE')card.append(element('p','Безпечний запис у Google поки недоступний. Текст і формули у вашій таблиці зберігаються.','muted'));
      const allowed=new Set(marks.requirements.filter(item=>Array.isArray(item.safeActions)&&item.safeActions.some(action=>typeof action==='string'&&action.toUpperCase()==='RECONCILE'))
        .map(item=>item.operationId).filter((value):value is string=>typeof value==='string'));
      const operationIds=unknown.map(operation=>operation.operationId).filter(id=>allowed.has(id));
      if(operationIds.length){const reconcile=element('button','Перевірити стан записів','small');reconcile.type='button';reconcile.disabled=options.disabled;
        reconcile.addEventListener('click',()=>options.reconcile(operationIds));card.append(reconcile);}
    }
    parent.append(card);
  }};
})();
