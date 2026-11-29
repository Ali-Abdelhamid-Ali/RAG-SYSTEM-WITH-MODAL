import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('burst-3500');
export default function () {run('burst-3500');}
export const handleSummary=summary;
