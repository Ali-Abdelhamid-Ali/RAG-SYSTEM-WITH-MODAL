"""Classify a bounded Error Log window without emitting remote error text.

Accept either the commissioning report's phase4 object or that object alone.
Only the exact native method `Session Stopped` is excluded from failure counts.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def classify_error_logs(window: dict) -> dict:
    before, after = window['error_count_before'], window['error_count_after']
    if type(before) is not int or type(after) is not int or not 0 <= before <= after:
        raise ValueError('invalid_error_log_window')
    counts = {'session_stopped': 0, 'other_errors': 0}
    for group in window['error_groups']:
        method, count = group.get('method'), group.get('n', 1)
        if type(count) is not int or count < 1 or not isinstance(method, str):
            raise ValueError('invalid_error_log_group')
        counts['session_stopped' if method == 'Session Stopped' else 'other_errors'] += count
    delta = after - before
    # A missing/truncated window must never be mistaken for a clean deploy.
    complete = sum(counts.values()) == delta
    return {'error_delta': delta, **counts, 'complete': complete,
            'passed': complete and counts['other_errors'] == 0}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.evidence.stat().st_size > 4 * 1024 * 1024:
            raise ValueError('evidence_too_large')
        evidence = json.loads(args.evidence.read_bytes())
        result = classify_error_logs(evidence.get('phase4', evidence))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print(json.dumps({'passed': False, 'error': 'invalid_error_log_evidence'}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
