import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('cold-start');
export default function () {run('cold-start');}
export const handleSummary=summary;
