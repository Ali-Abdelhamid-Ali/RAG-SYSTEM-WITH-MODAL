import {request} from '../http.js';
export function health(){return ['/v1/health/live','/v1/health/ready','/v1/health/chat/live','/v1/health/chat/ready'].map(p=>request('GET',p));}
