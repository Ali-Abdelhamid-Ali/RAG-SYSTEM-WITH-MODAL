import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('contract-all');
export default function () {run('contract-all');}
export const handleSummary=summary;
