import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('soak');
export default function () {run('soak');}
export const handleSummary=summary;
