import {check} from 'k6';
export const schemas={
 turn:{required:['request_id','status','message','citations','search_truncated'],types:{request_id:'string',status:'string',message:'string',citations:'array',search_truncated:'boolean'}},
 status:{required:['assistant_grounded'],types:{assistant_grounded:'boolean'}},
 courses:{required:['courses'],types:{courses:'array'}}, lessons:{required:['chapters'],types:{chapters:'array'}},
 turns:{required:['turns'],types:{turns:'array'}}, conversations:{required:['conversations'],types:{conversations:'array'}},
 files:{required:['files'],types:{files:'array'}}, items:{required:['items'],types:{items:'array'}},
 accepted:{required:['job_id','resource_id','version_id','status'],types:{job_id:'string',resource_id:'string',version_id:'string',status:'string'}},
 raven:{required:['messages'],types:{messages:'array'}},
 object:{required:[],types:{}},
};
export function parse(r,kind='object',envelope=false,expected=[200]) {
 let d;try{d=r.json();if(envelope)d=d.message.data;}catch(_){d=null;}
 const s=schemas[kind];
 const valid=!!d && typeof d==='object' && s.required.every(k=>k in d) && Object.keys(s.types).every(k=>s.types[k]==='array'?Array.isArray(d[k]):typeof d[k]===s.types[k]);
 check(r,{[`${kind}: status`]:()=>expected.includes(r.status),[`${kind}: schema`]:()=>valid});
 return valid?d:null;
}
const api=JSON.parse(open('/suite/lib/schemas/openapi.json'));
export function validate(value,schema,depth=0){
 if(depth>40)return false;
 if(schema.$ref){const name=schema.$ref.split('/').pop();return !!api.components.schemas[name] && validate(value,api.components.schemas[name],depth+1);}
 if(schema.anyOf && !schema.anyOf.some(s=>validate(value,s,depth+1)))return false;
 if(schema.oneOf && schema.oneOf.filter(s=>validate(value,s,depth+1)).length!==1)return false;
 if(schema.allOf && !schema.allOf.every(s=>validate(value,s,depth+1)))return false;
 if(schema.enum && !schema.enum.includes(value))return false;
 if('const' in schema && schema.const!==value)return false;
 if(schema.type==='null')return value===null;
 if(schema.type==='object'){
  if(value===null||Array.isArray(value)||typeof value!=='object')return false;
  if((schema.required||[]).some(k=>!(k in value)))return false;
  if(schema.additionalProperties===false && Object.keys(value).some(k=>!(k in (schema.properties||{}))))return false;
  return Object.entries(schema.properties||{}).every(([k,s])=>!(k in value)||validate(value[k],s,depth+1));
 }
 if(schema.type==='array')return Array.isArray(value) && (schema.minItems===undefined||value.length>=schema.minItems) && (schema.maxItems===undefined||value.length<=schema.maxItems) && value.every(v=>validate(v,schema.items||{},depth+1));
 if(schema.type==='string')return typeof value==='string' && (schema.minLength===undefined||value.length>=schema.minLength) && (schema.maxLength===undefined||value.length<=schema.maxLength);
 if(schema.type==='integer'||schema.type==='number')return typeof value==='number' && Number.isFinite(value) && (schema.type!=='integer'||Number.isInteger(value)) && (schema.minimum===undefined||value>=schema.minimum) && (schema.maximum===undefined||value<=schema.maximum);
 if(schema.type==='boolean')return typeof value==='boolean';
 return true;
}
export function operationSchema(method,template,status){return (api.operations[method+' '+template]||{})[String(status)];}
export function validateOperation(method,path,response){
 const literal=path.split('?')[0];
 const template=Object.keys(api.operations).find(k=>{
  if(!k.startsWith(method+' '))return false;
  const parts=k.slice(method.length+1).split('/'),actual=literal.split('/');
  return parts.length===actual.length && parts.every((p,i)=>p.startsWith('{')?!!actual[i]:p===actual[i]);
 });
 if(!template)return;
 const schema=api.operations[template][String(response.status)];
 if(!schema || !Object.keys(schema).length)return;
 let body;try{body=response.json();}catch(_){body=undefined;}
 check(response,{['OpenAPI '+template+' '+response.status]:()=>validate(body,schema)});
}
