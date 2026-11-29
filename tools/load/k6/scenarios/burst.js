import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('burst');
export default function () {run('burst');}
export const handleSummary=summary;
