'''Portable runner for exported AFR case bundles.

Usage: python -m src.client.case_runner bundle.json

Evaluates the frozen case checks against the recording and events inside the
bundle. It makes no network calls and opens no database connection.

Exit codes: 0 = pass or unscored (visual), 1 = fail or error, 2 = invalid bundle.
'''

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from src.services.afr import _evaluate_check


def evaluate_bundle(bundle: Any) -> dict:
    '''Evaluate a case bundle locally and return a deterministic result object.'''
    if not isinstance(bundle, dict):
        raise ValueError('bundle must be a JSON object')
    if bundle.get('schema_version') != 'afr-case-bundle/1':
        raise ValueError('unsupported bundle schema_version')
    manifest_sha256 = bundle.get('manifest_sha256')
    if not isinstance(manifest_sha256, str) or len(manifest_sha256) != 64:
        raise ValueError('bundle manifest_sha256 is invalid')
    case = bundle.get('case')
    if not isinstance(case, dict) or case.get('schema_version') != 'afr-case/1':
        raise ValueError('bundle case is invalid')
    definition = case.get('definition')
    if not isinstance(definition, dict):
        raise ValueError('bundle case definition is invalid')
    checks = definition.get('checks')
    if not isinstance(checks, list) or not checks:
        raise ValueError('bundle case checks are invalid')
    mode = str(definition.get('mode', 'recorded'))

    checks_out: list[dict] = []
    state = 'pass'
    if mode == 'visual':
        checks_out = [
            {'index': index, 'outcome': 'unscored',
             'reason': 'visual playback presents captured data only; no executable checks'}
            for index in range(len(checks))
        ]
        state = 'unscored'
    else:
        recording = bundle.get('recording')
        if not isinstance(recording, dict) or recording.get('schema_version') != 'afr-recording/1':
            state = 'error'
            checks_out = [
                {'index': index, 'outcome': 'error',
                 'reason': 'bundle recording is missing or invalid'}
                for index in range(len(checks))
            ]
        else:
            final_output = recording.get('final_output') or {}
            final_state = recording.get('final_state') or {}
            tool_results = recording.get('tool_results') or []
            events = []
            for event in bundle.get('events') or []:
                if isinstance(event, dict):
                    events.append({
                        'event_type': event.get('event_type'),
                        'payload': event.get('payload') or {},
                    })
            for index, check in enumerate(checks):
                outcome, reason = _evaluate_check(
                    check, final_output, final_state, tool_results, events,
                )
                checks_out.append({'index': index, 'outcome': outcome, 'reason': reason})
                if outcome != 'pass':
                    state = 'fail'

    return {
        'schema_version': 'afr-replay-result/1',
        'state': state,
        'network_calls': 0,
        'checks': checks_out,
        'manifest_sha256': manifest_sha256,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run an exported AFR case bundle.')
    parser.add_argument('bundle', help='path to a case bundle JSON file')
    args = parser.parse_args(argv)
    try:
        bundle = json.loads(Path(args.bundle).read_text(encoding='utf-8'))
        result = evaluate_bundle(bundle)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({'state': 'error', 'detail': str(exc)[:500]}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result['state'] in ('pass', 'unscored') else 1


if __name__ == '__main__':
    sys.exit(main())
