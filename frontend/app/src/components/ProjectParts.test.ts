import { expect, test } from 'vitest';
import { partContentKey, CatalogueEpoch, MemberLifecycle } from './ProjectParts';

test('part lifecycle keys include the cohort and every exact echo field',()=>{
 const s={groupRef:'g',scopeHash:'s',partRef:'a',runtimeRunId:'P-runtime-9007199254740993',number:2,count:2,rowCount:1};
 expect(partContentKey({...s})).toBe(partContentKey(s));
 for(const changed of [{...s,groupRef:'old'},{...s,scopeHash:'old'},{...s,partRef:'b'},{...s,runtimeRunId:'P-runtime-2'},{...s,rowCount:2}])expect(partContentKey(changed)).not.toBe(partContentKey(s));
});

test('catalogue epoch rejects older success/failure after reload/new group/UNKNOWN/error and on disposal',()=>{
 const epoch=new CatalogueEpoch();
 for(const fresh of ['new-group','UNKNOWN','503','valid']){
  const old=epoch.begin();const newer=epoch.begin();let state=fresh;
  if(epoch.current(old))state='old-success';expect(state).toBe(fresh);
  if(epoch.current(old))state='old-failure';expect(state).toBe(fresh);expect(epoch.current(newer)).toBe(true);
 }
 const old=epoch.begin();epoch.invalidate();expect(epoch.current(old)).toBe(false);
 const disposed=epoch.begin();epoch.dispose();expect(epoch.current(disposed)).toBe(false);
});

test('old Result write/final/source callbacks cannot touch a newly selected member lifecycle',()=>{
 const first=new MemberLifecycle();let local=0,coverage=0;
 const callback=first.completion(()=>local++,()=>coverage++);
 first.dispose();callback();expect(local).toBe(0);expect(coverage).toBe(1);
 const second=new MemberLifecycle();second.completion(()=>local++,()=>coverage++)();expect(local).toBe(1);expect(coverage).toBe(2);
 second.bind('new-head');const oldHead=second.completion(()=>local++,()=>coverage++);second.bind('newer-head');oldHead();expect(local).toBe(1);expect(coverage).toBe(3);
});
