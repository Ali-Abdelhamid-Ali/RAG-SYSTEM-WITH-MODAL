import {signed} from './signed.js';
import {multipart} from '../data/assets.js';
import {config} from '../config.js';
import {uuid} from '../data.js';
export const data={
 tree:owner=>signed('GET','/v1/data/library/tree?course_ref='+encodeURIComponent(config.courseRef),null,'library',owner,null),
 files:owner=>signed('GET','/v1/data/my-files?course_ref='+encodeURIComponent(config.courseRef),null,'library',owner,null),
 upload:(owner,file)=>{const f=multipart({course_ref:config.courseRef,idempotency_key:uuid()},[{field:'file',...file}]);return signed('POST','/v1/data/documents',f.body,'library',owner,null,{headers:{'Content-Type':f.type},expected:[202]});},
 remove:(owner,id)=>signed('DELETE','/v1/data/my-files/'+id,null,'library',owner,null,{endpoint:'/v1/data/my-files/{file_id}',expected:[202,204]}),
};
