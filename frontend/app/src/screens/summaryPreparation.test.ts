import { expect, test, vi } from 'vitest';
import { SummaryPreparation } from './summaryPreparation';
const capture={projectId:'p',snapshot:{snapshotId:'a'.repeat(64)}};
const body={requestId:'11111111-1111-4111-8111-111111111111',snapshotId:capture.snapshot.snapshotId};
const path='/v1/operator/intake/p/workflow/initialize';
const key='cabinet.command.p:intake-summary';
const confirmed={workflow:{projectId:'p',expected:{snapshotId:body.snapshotId}}};
function memory(){const values=new Map<string,string>();return {values,getItem:(key:string)=>values.get(key)??null,setItem:(key:string,value:string)=>{values.set(key,value);},removeItem:(key:string)=>{values.delete(key);}};}
test('the summary restores an earlier settings initialization without replacing its identity',async()=>{
 const storage=memory(),oldKey='cabinet.command.p:settings';
 storage.values.set(oldKey,JSON.stringify({url:path,body}));
 const send=vi.fn().mockResolvedValue(confirmed);
 const command=new SummaryPreparation('p',storage,send);
 await expect(command.execute(capture,false)).rejects.toThrow();
 expect(send).not.toHaveBeenCalled();expect(storage.values.has(key)).toBe(false);
 await command.execute(capture,true);
 expect(send.mock.calls).toEqual([[path,body]]);expect(storage.values.size).toBe(0);
});
test('other settings actions keep their key and two initialization identities refuse replay',async()=>{
 const storage=memory(),oldKey='cabinet.command.p:settings';
 const draft=JSON.stringify({url:path.replace('/initialize','/context/draft'),body:{requestId:body.requestId}});
 storage.values.set(oldKey,draft);
 const send=vi.fn().mockResolvedValue(confirmed);
 await new SummaryPreparation('p',storage,send).execute(capture,false);
 expect(storage.values.get(oldKey)).toBe(draft);expect(send).toHaveBeenCalledTimes(1);
 storage.values.set(oldKey,JSON.stringify({url:path,body}));
 storage.values.set(key,JSON.stringify({url:path,body:{...body,requestId:'22222222-2222-4222-8222-222222222222'}}));
 const saved=[...storage.values];
 const command=new SummaryPreparation('p',storage,send);
 for(const replay of [false,true])await expect(command.execute(capture,replay)).rejects.toThrow();
 expect(send).toHaveBeenCalledTimes(1);expect([...storage.values]).toEqual(saved);
});
test('existing project pending cannot silently initialize a newly captured snapshot',async()=>{
 const storage=memory();storage.values.set(key,JSON.stringify({url:path,body}));const send=vi.fn();
 const command=new SummaryPreparation('p',storage,send);
 await expect(command.execute({...capture,snapshot:{snapshotId:'b'.repeat(64)}},false)).rejects.toThrow();
 await expect(command.execute({...capture,snapshot:{snapshotId:'b'.repeat(64)}},true)).rejects.toThrow();
 expect(send).not.toHaveBeenCalled();expect(JSON.parse(storage.values.get(key)!).body).toEqual(body);
});
test('lost response remains durable and explicit replay uses original identity after restore',async()=>{
 const storage=memory();const send=vi.fn().mockRejectedValueOnce(new Error('lost')).mockResolvedValueOnce(confirmed);
 const command=new SummaryPreparation('p',storage,send,()=>body.requestId);
 await expect(command.execute(capture,false)).rejects.toThrow();
 const restored=new SummaryPreparation('p',storage,send);
 expect(restored.pending).toBe(true);await expect(restored.execute(capture,false)).rejects.toThrow();expect(send).toHaveBeenCalledTimes(1);
 await restored.execute(capture,true);expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);expect(restored.pending).toBe(false);expect(storage.values.has(key)).toBe(false);
});
test('malformed pending or failed durable save never sends; invalid confirmation retains identity',async()=>{
 const storage=memory();storage.values.set(key,'broken');const send=vi.fn();
 await expect(new SummaryPreparation('p',storage,send).execute(capture,false)).rejects.toThrow();expect(send).not.toHaveBeenCalled();
 await expect(new SummaryPreparation('p',{...memory(),setItem:()=>{throw new Error('blocked');}},send).execute(capture,false)).rejects.toThrow();expect(send).not.toHaveBeenCalled();
 const valid=memory();send.mockResolvedValue({workflow:{projectId:'p',expected:{snapshotId:'b'.repeat(64)}}});
 const command=new SummaryPreparation('p',valid,send,()=>body.requestId);await expect(command.execute(capture,false)).rejects.toThrow();
 expect(command.pending).toBe(true);expect(JSON.parse(valid.values.get(key)!).body).toEqual(body);
});
