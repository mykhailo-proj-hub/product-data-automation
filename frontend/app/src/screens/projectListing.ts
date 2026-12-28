export interface Project {
  projectId:string;
  projectName?:string;
  collectionMode?:'M01'|'LEGACY';
  manufacturer?:string|null;
  ready?:boolean;
  maxRows?:number;
  validatedRowCount?:number;
  pendingSnapshotId?:string;
}
export interface ProjectListing {projects:Project[];listingIncomplete:boolean;}
export const PROJECT_LIST_URL='/v1/operator/projects?view=summary';
export function parseProjectListing(value:unknown):ProjectListing {
  if(!value||typeof value!=='object'||Array.isArray(value))throw new Error('Invalid project listing');
  const listing=value as Partial<ProjectListing>;
  if(typeof listing.listingIncomplete!=='boolean'||!Array.isArray(listing.projects))throw new Error('Invalid project listing');
  let incomplete=listing.listingIncomplete;
  const projects:Project[]=[];
  for(const row of listing.projects){
    if(!row||typeof row!=='object'||typeof row.projectId!=='string'||!/^[A-Za-z0-9_-]{1,64}$/.test(row.projectId))throw new Error('Invalid project summary');
    if(!['M01','LEGACY'].includes(row.collectionMode??'')){
      projects.push({projectId:row.projectId,ready:false,maxRows:0});
      incomplete=true;
      continue;
    }
    if(row.manufacturer!=null&&typeof row.manufacturer!=='string')throw new Error('Invalid project summary');
    if(row.projectName!==undefined&&typeof row.projectName!=='string')throw new Error('Invalid project name');
    projects.push(row);
  }
  return {projects,listingIncomplete:incomplete};
}

export function pendingIntake(value:unknown,projectId:string):Project|null {
  if(!value)return null;
  let rows:Project[];
  try {rows=parseProjectListing(value).projects.filter(row=>row.projectId===projectId);}
  catch {return null;}
  const [row]=rows;
  return rows.length===1&&row&&awaitsSettings(row)?row:null;
}

export function awaitsSettings(row:Project):boolean {
  const {pendingSnapshotId:id,validatedRowCount:count}=row;
  return row.collectionMode==='M01'&&row.ready===false&&typeof id==='string'&&/^[a-f0-9]{64}$/.test(id)
    &&typeof count==='number'&&Number.isInteger(count)&&count>0&&count<=2000;
}
