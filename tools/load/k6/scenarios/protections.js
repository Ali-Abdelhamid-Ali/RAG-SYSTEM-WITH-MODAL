import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('protections');
export default function () {run('protections');}
export const handleSummary=summary;
