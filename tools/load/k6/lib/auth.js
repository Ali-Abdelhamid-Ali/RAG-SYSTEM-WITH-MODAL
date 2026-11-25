import { SharedArray } from 'k6/data';
import exec from 'k6/execution';
const tokens = new SharedArray('tokens', () => {
  const rows = open(__ENV.TOKENS_FILE || '/tokens').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  if (!rows.length || new Set(rows).size !== rows.length) throw new Error('TOKENS_FILE must contain distinct tokens');
  return rows;
});
export function token() {
  const i = exec.scenario.iterationInTest;
  if (i >= tokens.length * 10) throw new Error('Token budget exhausted: supply more students for the 10/5-minute limit');
  return tokens[i % tokens.length];
}
