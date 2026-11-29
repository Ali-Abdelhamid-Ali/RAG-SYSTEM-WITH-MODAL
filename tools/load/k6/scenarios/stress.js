import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('stress');
export default function () {run('stress');}
export const handleSummary=summary;
