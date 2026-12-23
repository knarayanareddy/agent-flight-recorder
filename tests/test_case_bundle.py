'''Portable case bundle runner and idempotency/quota helper tests.'''

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.client.case_runner import evaluate_bundle, main as runner_main
from src.core.ratelimit import SlidingWindowRateLimiter
from src.services.idempotency import idempotency_expired


def _bundle(**overrides):
    case = {
        'id': '00000000-0000-4000-8000-000000000010',
        'project_id': '00000000-0000-4000-8000-000000000001',
        'schema_version': 'afr-case/1',
        'version': 1,
        'manifest_sha256': 'a' * 64,
        'definition': {
            'run_id': '00000000-0000-4000-8000-000000000002',
            'run_revision': 1,
            'name': 'bundle case',
            'mode': 'recorded',
            'checks': [{'kind': 'json_equals', 'path': '/ok', 'expected': True}],
            'fixture_artifact_ids': [],
        },
        'created_at': '2026-12-23T10:00:00Z',
    }
    bundle = {
        'schema_version': 'afr-case-bundle/1',
        'exported_at': '2026-12-23T10:00:00Z',
        'manifest_sha256': 'a' * 64,
        'case': case,
        'recording': {
            'schema_version': 'afr-recording/1',
            'final_output': {'ok': True},
            'final_state': {},
            'tool_results': [],
        },
        'events': [],
    }
    bundle.update(overrides)
    return bundle


def test_bundle_pass_and_fail_states():
    passed = evaluate_bundle(_bundle())
    assert passed['state'] == 'pass'
    assert passed['network_calls'] == 0
    assert passed['checks'][0]['outcome'] == 'pass'

    bundle = _bundle()
    bundle['recording']['final_output'] = {'ok': False}
    failed = evaluate_bundle(bundle)
    assert failed['state'] == 'fail'
    assert failed['checks'][0]['outcome'] == 'fail'


def test_bundle_event_checks_use_exported_events():
    bundle = _bundle()
    bundle['case']['definition']['checks'] = [
        {'kind': 'event_sequence', 'path': '',
         'expected': ['run.started', 'tool.requested', 'run.finished']},
        {'kind': 'token_budget', 'path': '', 'expected': 50},
    ]
    bundle['events'] = [
        {'event_type': 'run.started', 'payload': {}},
        {'event_type': 'tool.requested', 'payload': {'input_tokens': 10}},
        {'event_type': 'run.finished', 'payload': {'output_tokens': 15}},
    ]
    result = evaluate_bundle(bundle)
    assert result['state'] == 'pass'


def test_bundle_errors_and_cli_exit_codes(tmp_path: Path):
    bundle = _bundle()
    bundle['recording']['schema_version'] = 'wrong'
    assert evaluate_bundle(bundle)['state'] == 'error'
    bad = {'schema_version': 'wrong'}
    try:
        evaluate_bundle(bad)
        assert False, 'invalid bundle must raise'
    except ValueError:
        pass
    good_file = tmp_path / 'good.json'
    good_file.write_text(json.dumps(_bundle()))
    assert runner_main([str(good_file)]) == 0
    fail_file = tmp_path / 'fail.json'
    bad_bundle = _bundle()
    bad_bundle['recording']['final_output'] = {'ok': False}
    fail_file.write_text(json.dumps(bad_bundle))
    assert runner_main([str(fail_file)]) == 1
    assert runner_main([str(tmp_path / 'missing.json')]) == 2


def test_idempotency_expiry_helper():
    now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    assert idempotency_expired(now - timedelta(seconds=1), now) is True
    assert idempotency_expired(now, now) is True
    assert idempotency_expired(now + timedelta(seconds=1), now) is False
    assert idempotency_expired('2026-12-23T09:59:59Z', now) is True
    assert idempotency_expired(None, now) is False


def test_sliding_window_rate_limiter():
    clock = {'now': 100.0}
    limiter = SlidingWindowRateLimiter(2, window_seconds=60.0, clock=lambda: clock['now'])
    assert limiter.allow('a') == (True, 0)
    assert limiter.allow('a') == (True, 0)
    allowed, retry_after = limiter.allow('a')
    assert allowed is False
    assert retry_after >= 1
    assert limiter.allow('b') == (True, 0)
    clock['now'] = 161.0
    assert limiter.allow('a') == (True, 0)


def test_sliding_window_disabled_when_limit_zero():
    limiter = SlidingWindowRateLimiter(0)
    for _ in range(5):
        assert limiter.allow('a') == (True, 0)
