import { askFlow, summary } from '../lib/workload.js';
import { options as makeOptions } from '../lib/options.js';
export const options = makeOptions('stress');
export default function () { askFlow(); }
export const handleSummary = summary;
