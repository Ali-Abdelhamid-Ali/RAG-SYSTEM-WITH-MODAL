import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('capacity-steps');
export default function () {run('capacity-steps');}
export const handleSummary=summary;
