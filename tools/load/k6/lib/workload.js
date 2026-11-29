import {token} from './auth.js';
import {ask} from './journeys/mobile.js';
export function askFlow(){return ask(token());}
export {summary} from './summary.js';
