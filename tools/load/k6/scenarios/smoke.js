import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('smoke');
export default function () {run('smoke');}
export const handleSummary=summary;
