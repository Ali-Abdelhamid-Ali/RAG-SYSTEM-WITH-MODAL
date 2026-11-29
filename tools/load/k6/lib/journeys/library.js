import {check} from 'k6';
import {data} from '../clients/data.js';
import {admin,adminUpload} from '../clients/admin.js';
import {processStatus} from '../clients/processes.js';
import {actor} from '../auth.js';
import {parse} from '../schemas/index.js';
import {documents} from '../data/assets.js';
import {config} from '../config.js';
import {Poller} from '../polling.js';
import {isBackoff,phase} from '../http.js';
import {timedOut} from '../metrics.js';
export function waitJob(owner,id){
 const end=Date.now()+config.pollSeconds*1000,poll=new Poller(end);let d;
 while(true){
  const response=poll.next(options=>processStatus(owner,id,options));
  if(!response)break;
  if(isBackoff(response))continue;
  d=parse(response);if(!d)return null;
  if(['completed','succeeded','ready','indexed'].includes(d.status))return d;
  if(['failed','cancelled','uncertain'].includes(d.status)){check(d,{'ingestion succeeded':()=>false});return null;}
 }
 timedOut.add(1,{journey:'ingestion',phase:phase()});
 check(d,{'ingestion deadline':()=>false});return null;
}
export function ingestion(t){
 const {owner}=actor(t);parse(data.tree(owner),'items');parse(data.files(owner),'items');
 for(const file of documents){const d=parse(data.upload(owner,file),'accepted',false,[202]);if(d){waitJob(owner,d.job_id);data.remove(owner,d.resource_id);}}
}
export function administration(){
 const owner='moderator@load-test.invalid';
 parse(admin('GET','/tree?course_ref='+encodeURIComponent(config.courseRef)),'items');
 const list=parse(admin('GET','?course_ref='+encodeURIComponent(config.courseRef)),'items');
 if(list)for(const resource of list.items.slice(0,1)){
  const v=parse(admin('GET','/'+resource.id+'/versions'),'items');
  if(v && v.items.length)parse(admin('GET','/'+resource.id+'/versions/'+v.items[0].id+'/preview'));
 }
 const d=parse(adminUpload(documents[0]),'accepted',false,[202]);
 if(d){waitJob(owner,d.job_id);parse(admin('GET','/'+d.resource_id+'/versions'),'items');parse(admin('GET','/'+d.resource_id+'/versions/'+d.version_id+'/preview'));admin('PATCH','/'+d.resource_id+'/publication',{published:true,version_id:d.version_id});admin('PATCH','/'+d.resource_id+'/publication',{published:false});const job=parse(admin('POST','/'+d.resource_id+'/reindex',null,[202]),'accepted',false,[202]);if(job)waitJob(owner,job.job_id);admin('DELETE','/'+d.resource_id,null,[202,204]);}
}
