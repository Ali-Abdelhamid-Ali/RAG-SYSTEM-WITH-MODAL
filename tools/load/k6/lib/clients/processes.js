import {signed} from './signed.js';
export function processStatus(owner,id){return signed('GET','/v1/processes/'+id,null,'library',owner,null,{endpoint:'/v1/processes/{job_id}'});}
