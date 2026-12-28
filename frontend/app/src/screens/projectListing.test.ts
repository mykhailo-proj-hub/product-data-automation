import { expect, test } from 'vitest';
import { parseProjectListing, pendingIntake } from './projectListing';
test('summary envelope accepts explicit modes and exposes incompleteness',()=>{
 expect(parseProjectListing({projects:[{projectId:'m',collectionMode:'M01',manufacturer:null}],listingIncomplete:true})).toMatchObject({listingIncomplete:true,projects:[{projectId:'m'}]});
});
test('old arrays, unknown mode and missing flags never become a fake empty list',()=>{
 for(const value of [[],{projects:[]},{projects:[{projectId:'../bad'}],listingIncomplete:false}])expect(()=>parseProjectListing(value)).toThrow();
});

test('malformed unknown-mode identity is visible but loses all stale capabilities',()=>{
 const listing=parseProjectListing({projects:[{projectId:'p',collectionMode:'UNKNOWN',ready:true,maxRows:30,manufacturer:'stale',validatedRowCount:999}],listingIncomplete:false});
 expect(listing).toEqual({projects:[{projectId:'p',ready:false,maxRows:0}],listingIncomplete:true});
});

test('only one exact M01 summary can resume a saved uninitialized intake',()=>{
 const row={projectId:'P',collectionMode:'M01',pendingSnapshotId:'a'.repeat(64),validatedRowCount:2,ready:false};
 const listing=(...projects:unknown[])=>({projects,listingIncomplete:false});
 expect(pendingIntake(listing({...row,projectId:'Q'},row),'P')?.pendingSnapshotId).toBe(row.pendingSnapshotId);
 for(const invalid of [null,[],{},listing(),listing({...row,projectId:'Q'}),listing(row,row),
    listing({...row,collectionMode:'UNKNOWN'}),listing({...row,collectionMode:'LEGACY'}),
    listing({...row,pendingSnapshotId:undefined}),listing({...row,pendingSnapshotId:'b'.repeat(63)}),
    listing({...row,pendingSnapshotId:'../order'}),listing({...row,validatedRowCount:1.3})]){
  expect(pendingIntake(invalid,'P')).toBeNull();
 }
});