import {run} from '../lib/mix.js';
import {options as makeOptions} from '../lib/options.js';
import {summary} from '../lib/summary.js';
export const options=makeOptions('ingestion-under-load');
export default function () {run('ingestion-under-load');}
export const handleSummary=summary;
