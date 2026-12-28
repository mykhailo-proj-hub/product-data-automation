interface Draft {
 fields: Record<string,{value:unknown}>;
 inputSummary?: {manufacturers?:Record<string,string[]>};
 questions?: string[];
}

// UI projection only. The existing server independently validates resolution.
export function manufacturerConfirmation(draft:Draft|undefined,changes:Record<string,unknown>) {
 const original=Object.keys(draft?.inputSummary?.manufacturers||{}).sort();
 const value=Object.prototype.hasOwnProperty.call(changes,'manufacturer')?changes.manufacturer:draft?.fields.manufacturer?.value;
 const manufacturer=typeof value==='string'?value.trim():'';
 const observed=[...new Set([...original,manufacturer].filter(Boolean))].sort();
 const required=observed.length>1||Boolean(draft?.questions?.some(code=>code==='MANUFACTURER_CONFLICT'||code==='MANUFACTURER_RESOLUTION_STALE'));
 const resolution=Object.prototype.hasOwnProperty.call(changes,'manufacturerResolution')?changes.manufacturerResolution:draft?.fields.manufacturerResolution?.value;
 const r=resolution&&typeof resolution==='object'?resolution as {manufacturer?:unknown;observedManufacturers?:unknown}:null;
 const confirmed=Boolean(manufacturer&&r?.manufacturer===manufacturer&&Array.isArray(r.observedManufacturers)
  &&r.observedManufacturers.length===observed.length&&r.observedManufacturers.every((entry,index)=>entry===observed[index]));
 return {manufacturer,originals:original,observed,required,confirmed};
}
