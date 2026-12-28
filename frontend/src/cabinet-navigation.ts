/** URL state is deliberately independent of the API and mutation payloads. */
interface CabinetRoute { view: string; run: string | null; row: string | null; key: string | null; field: string | null; tab: string; q: string; exceptions: boolean; }
const CabinetNavigation = (()=>{
  const views=['home','activity','review','context'],tabs=['fields','final','history','export'];
  function normalize(value: Partial<CabinetRoute>): CabinetRoute {
    const view=views.includes(value.view||'')?value.view!:'home';
    return {view,run:view==='review'?value.run||null:null,row:view==='review'?value.row||null:null,key:view==='review'?value.key||null:null,field:view==='review'?value.field||null:null,tab:tabs.includes(value.tab||'')?value.tab!:'fields',q:view==='review'?value.q||'':'',exceptions:view==='review'&&value.exceptions===true};
  }
  const limits: Record<string,number>={view:16,run:256,row:256,key:512,field:256,tab:16,q:500,exceptions:1};
  function problem(hash: string): string {
    const raw=hash.replace(/^#/,'');
    if(raw.length>8192||/%(?![a-f0-9]{2})/i.test(raw))return 'Посилання містить некоректні або надто довгі параметри. Відкрито огляд проєктів.';
    const params=new URLSearchParams(raw);
    for(const [name,limit] of Object.entries(limits)){
      const values=params.getAll(name);
      if(values.length>1||values.some(value=>value.length>limit||/[\u0000-\u001f\u007f\ufffd]/.test(value)))return 'Посилання містить повторені, некоректні або надто довгі параметри. Відкрито огляд проєктів.';
    }
    return '';
  }
  function parse(hash: string): CabinetRoute {
    if(problem(hash))return normalize({view:'home'});
    const p=new URLSearchParams(hash.replace(/^#/,''));
    return normalize({view:p.get('view')||'home',run:p.get('run'),row:p.get('row'),key:p.get('key'),field:p.get('field'),tab:p.get('tab')||'fields',q:p.get('q')||'',exceptions:p.get('exceptions')==='1'});
  }
  function serialize(value: Partial<CabinetRoute>): string {
    const r=normalize(value),p=new URLSearchParams();
    p.set('view',r.view);
    if(r.view==='review'){
      if(r.run)p.set('run',r.run);
      if(r.row)p.set('row',r.row);
      if(r.key)p.set('key',r.key);
      if(r.field)p.set('field',r.field);
      p.set('tab',r.tab);
      if(r.q)p.set('q',r.q);
      if(r.exceptions)p.set('exceptions','1');
    }
    return '#'+p.toString();
  }
  return {parse,serialize,normalize,problem};
})();
