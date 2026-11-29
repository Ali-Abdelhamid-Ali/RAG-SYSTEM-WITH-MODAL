import {request} from '../http.js';
import {headers} from './signer.js';
import {config} from '../config.js';
import {uuid} from '../data.js';
export function signed(method,path,body,purpose,owner,channel,extra={}) {
 const bytes=body===null?'':(typeof body==='string' || body instanceof ArrayBuffer)?body:JSON.stringify(body);
 const base=extra.base||config.base;
 return request(method,path,bytes||null,{...extra,base,headers:{'Content-Type':'application/json',...extra.headers,...headers(method,base+path,bytes,purpose,owner,channel,uuid())}});
}
