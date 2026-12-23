'''Contract drift guard: implemented routes must match contracts/openapi.yaml.'''

from scripts.check_contract_drift import compute_drift


def test_app_routes_and_models_match_contract():
    findings = compute_drift()
    assert findings == [], '\n'.join(findings)
