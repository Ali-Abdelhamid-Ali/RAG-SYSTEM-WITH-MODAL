import {signed} from './signed.js';
import {multipart} from '../data/assets.js';
import {config} from '../config.js';
import {uuid} from '../data.js';
export function admin(method,suffix='',body=null,expected=[200]) {
 return signed(method,'/v1/admin/academic-resources'+suffix,body,'library-admin','moderator@load-test.invalid',null,{expected,endpoint:'/v1/admin/academic-resources'+suffix.split('?')[0].replace(/[0-9a-f]{8}-[0-9a-f-]{27,}/g,'{id}')});
}
export function adminUpload(file) {
 const f=multipart({course_ref:config.courseRef,chapter_ref:config.chapterRef,lesson_ref:'lms:lesson:'+config.lesson,idempotency_key:uuid()},[{field:'file',...file}]);
 return signed('POST','/v1/admin/academic-resources',f.body,'library-admin','moderator@load-test.invalid',null,{headers:{'Content-Type':f.type},expected:[202]});
}
