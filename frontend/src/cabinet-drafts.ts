/** Local drafts are separate from immutable operator-* request replay snapshots. */
interface CabinetDraftRecord { kind: 'final' | 'decision' | 'brand'; owner: string; identity: unknown; data: unknown; updatedAt?: string; }
const CabinetDrafts = (()=>{
  const namespace='cabinet-drafts-v1',records=new Map<string,CabinetDraftRecord>();
  let storageFailed=false,unpersisted=false;
  function canonical(value: unknown): string {
    if(value===undefined)return 'undefined';
    if(value===null||typeof value!=='object')return JSON.stringify(value);
    if(Array.isArray(value))return '['+value.map(canonical).join(',')+']';
    return '{'+Object.keys(value).sort().map(k=>JSON.stringify(k)+':'+canonical((value as Record<string,unknown>)[k])).join(',')+'}';
  }
  const key=(record: Pick<CabinetDraftRecord,'kind'|'owner'|'identity'>)=>canonical([record.kind,record.owner,record.identity]);
  try{
    const raw=sessionStorage.getItem(namespace);
    if(raw){
      const stored=JSON.parse(raw);
      if(stored.version!==1||!Array.isArray(stored.records))throw new Error('Invalid draft storage');
      for(const record of stored.records){
        if(!record||!['final','decision','brand'].includes(record.kind)||typeof record.owner!=='string'||!record.identity||!record.data)throw new Error('Invalid draft record');
        records.set(key(record),record);
      }
    }
  }catch{storageFailed=true;}
  function persist(){
    try{sessionStorage.setItem(namespace,JSON.stringify({version:1,records:[...records.values()]}));unpersisted=false;}
    catch{storageFailed=true;unpersisted=records.size>0;}
  }
  function put(record: CabinetDraftRecord){records.set(key(record),structuredClone({...record,updatedAt:new Date().toISOString()}));persist();}
  function remove(record: CabinetDraftRecord){records.delete(key(record));persist();}
  function list(kind: CabinetDraftRecord['kind'],owner: string){return [...records.values()].filter(r=>r.kind===kind&&r.owner===owner);}
  function get(kind: CabinetDraftRecord['kind'],owner: string,identity: unknown){return records.get(key({kind,owner,identity}));}
  return {canonical,key,put,remove,list,get,hasDrafts:()=>records.size>0,storageFailed:()=>storageFailed,unpersisted:()=>unpersisted};
})();
