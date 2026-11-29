import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('mixed-channels');
export default function () {run('mixed-channels');}
export const handleSummary=summary;
