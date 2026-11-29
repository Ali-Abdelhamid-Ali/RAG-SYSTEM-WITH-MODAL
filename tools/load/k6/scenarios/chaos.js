import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('chaos');
export default function () {run('chaos');}
export const handleSummary=summary;
