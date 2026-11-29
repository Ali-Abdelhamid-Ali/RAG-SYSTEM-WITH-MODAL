import {signed} from './signed.js';
export function processStatus(owner,id,settings={}){return signed('GET','/v1/processes/'+id,null,'library',owner,null,{...settings,endpoint:'/v1/processes/{job_id}'});}
