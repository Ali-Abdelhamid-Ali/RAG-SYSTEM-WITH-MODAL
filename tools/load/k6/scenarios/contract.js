import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('contract');
export default function () {run('contract');}
export const handleSummary=summary;
