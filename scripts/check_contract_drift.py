'''Fail closed when implemented routes or schemas drift from the contract.

Compares contracts/openapi.yaml with the FastAPI app's generated schema:
  * every contract path+method must exist in the app, and vice versa;
  * request body property names and success JSON response property names must
    match for operations that declare a JSON schema in both places.
'''

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
CONTRACT_PATH = ROOT / 'contracts' / 'openapi.yaml'
HTTP_METHODS = {'get', 'post', 'put', 'delete', 'patch'}


def _operations(document: dict) -> dict[tuple[str, str], dict]:
    operations: dict[tuple[str, str], dict] = {}
    for path, item in (document.get('paths') or {}).items():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method.lower() in HTTP_METHODS and isinstance(operation, dict):
                operations[(path, method.lower())] = operation
    return operations


def _resolve_ref(document: dict, ref: str | None) -> dict | None:
    if not isinstance(ref, str) or not ref.startswith('#/components/schemas/'):
        return None
    name = ref.rsplit('/', 1)[-1]
    schema = ((document.get('components') or {}).get('schemas') or {}).get(name)
    return schema if isinstance(schema, dict) else None


def _json_schema(document: dict, content: Any) -> dict | None:
    if not isinstance(content, dict):
        return None
    media = content.get('application/json')
    if not isinstance(media, dict):
        return None
    schema = media.get('schema')
    if not isinstance(schema, dict):
        return None
    if '$ref' in schema:
        return _resolve_ref(document, schema.get('$ref'))
    return schema


def _properties(document: dict, content: Any) -> set[str] | None:
    schema = _json_schema(document, content)
    if schema is None:
        return None
    props = schema.get('properties')
    if not isinstance(props, dict):
        return set()
    return set(props)


def _success_response(operation: dict, status: str) -> Any:
    responses = operation.get('responses') or {}
    response = responses.get(status)
    if not isinstance(response, dict):
        return None
    return (response.get('content') or {})


def compute_drift(contract_path: Path | None = None, app: Any = None) -> list[str]:
    '''Return human-readable drift findings; an empty list means no drift.'''
    contract_path = contract_path or CONTRACT_PATH
    contract = yaml.safe_load(Path(contract_path).read_text(encoding='utf-8'))
    if app is None:
        from src.main import app as fastapi_app
        app = fastapi_app
    generated = app.openapi()
    contract_ops = _operations(contract)
    app_ops = {
        key: value for key, value in _operations(generated).items()
        if key[0].startswith('/api/v1/')
    }
    findings: list[str] = []
    for key in sorted(set(contract_ops) - set(app_ops)):
        findings.append(f'missing route in app: {key[1].upper()} {key[0]}')
    for key in sorted(set(app_ops) - set(contract_ops)):
        findings.append(f'undocumented route in contract: {key[1].upper()} {key[0]}')

    for key in sorted(set(contract_ops) & set(app_ops)):
        contract_op = contract_ops[key]
        app_op = app_ops[key]
        label = f'{key[1].upper()} {key[0]}'
        contract_request = (contract_op.get('requestBody') or {}).get('content')
        app_request = (app_op.get('requestBody') or {}).get('content')
        if contract_request is not None:
            contract_props = _properties(contract, contract_request)
            app_props = _properties(generated, app_request)
            if contract_props == set() and app_request is None:
                pass  # empty request schema: app accepts no body
            elif contract_props is None or app_props is None:
                findings.append(f'{label}: request body JSON schema missing on one side')
            elif contract_props != app_props:
                findings.append(
                    f'{label}: request properties differ '
                    f'(contract={sorted(contract_props)}, app={sorted(app_props)})'
                )

        contract_responses = contract_op.get('responses') or {}
        success_codes = [
            code for code, response in contract_responses.items()
            if str(code).startswith('2') and isinstance(response, dict)
            and 'application/json' in (response.get('content') or {})
        ]
        for status in success_codes:
            contract_props = _properties(contract, _success_response(contract_op, status))
            app_props = _properties(generated, _success_response(app_op, status))
            if contract_props is None or app_props is None:
                findings.append(f'{label} {status}: response JSON schema missing on one side')
            elif contract_props != app_props:
                findings.append(
                    f'{label} {status}: response properties differ '
                    f'(contract={sorted(contract_props)}, app={sorted(app_props)})'
                )
    return findings


def main() -> int:
    findings = compute_drift()
    print(json.dumps({'drift': bool(findings), 'findings': findings}, indent=2))
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
