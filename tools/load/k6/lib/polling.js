import {sleep} from 'k6';
import {config} from './config.js';
import {retryAfter} from './http.js';

// One clock and one request budget for all polling endpoints in a journey.
export class Poller {
 constructor(deadline, response=null) {
  this.deadline=deadline;
  this.schedule(response);
 }
 schedule(response) {
  const seconds=Math.max(1,config.pollInterval,response?retryAfter(response,config.pollInterval):0);
  this.nextAt=Date.now()+seconds*1000;
 }
 next(call) {
  if(this.nextAt>=this.deadline)return null;
  const wait=this.nextAt-Date.now();
  if(wait>0)sleep(wait/1000);
  if(Date.now()>=this.deadline)return null;
  const response=call({deadline:this.deadline,backoff:true});
  this.schedule(response);
  return response;
 }
}
