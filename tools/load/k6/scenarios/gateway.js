import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('gateway');
export default function () {run('gateway');}
export const handleSummary=summary;
