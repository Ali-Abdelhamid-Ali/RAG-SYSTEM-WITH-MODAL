import {signed} from './signed.js';
import {config} from '../config.js';
export function gateway(){
 const opts={base:config.gateway};
 return [signed('GET','/readyz',null,'gateway',null,null,opts),
 signed('POST','/v1/chat/completions',{model:config.chatModel,messages:[{role:'user',content:'Explain the cornea'}],max_tokens:512},'gateway',null,null,opts),
 signed('POST','/v1/hybrid/embeddings',{model:config.embeddingModel,input:['The cornea refracts light']},'gateway',null,null,opts),
 signed('POST','/v1/rerank',{model:config.rerankModel,query:'cornea',documents:['The cornea refracts light']},'gateway',null,null,opts)];
}
