'''OIDC token verification.

Production runtime verifies OIDC JWT access tokens against the configured
issuer's JWKS. Verification is fail-closed: if OIDC is not configured, the
issuer/audience does not match, or the key cannot be fetched, every token is
rejected. JWKS are cached for at most one hour and refreshed on an unknown key
id with a cooldown. Only the configured issuer discovery/JWKS URLs are used;
``jku``/``x5u`` headers from the token are never followed.

Tests / local development only: :class:`OidcStubProvider` issues signed,
JWT-like stub tokens and verifies them using only the Python standard library.
It is a test double, not a production identity provider.
'''

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

import httpx

from src.core.config import settings
from src.core.security import UserContext

# Issuer for the local test IdP. Not a production authority; never used to
# issue tokens accepted outside test/dev override paths.
TEST_ISSUER = 'http://test-idp.local/oidc'

APPROVED_JWT_ALGORITHMS = (
    'RS256', 'RS384', 'RS512',
    'ES256', 'ES384', 'ES512',
    'PS256', 'PS384', 'PS512',
    'EdDSA',
)
MAX_TOKEN_LENGTH = 16384
MAX_RESPONSE_BYTES = 1024 * 1024
DISCOVERY_CACHE_SECONDS = 3600.0
JWKS_CACHE_SECONDS = 3600.0
JWKS_REFRESH_COOLDOWN_SECONDS = 30.0

# Module-level test verifier. None by default. Configured only by tests via
# configure_oidc_verifier(). Production uses get_production_verifier().
_oidc_verifier: Optional['OidcStubProvider'] = None
_production_verifier: Optional['OidcJwtVerifier'] = None
_production_config: Optional[Tuple[str, str, Optional[str], float]] = None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(data: str) -> bytes:
    padding = '=' * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign_payload(secret: str, payload: Dict) -> str:
    header = _b64url(b'{"alg":"HS256","typ":"JWT"}')
    body = _b64url(json.dumps(payload, separators=(',', ':')).encode('utf-8'))
    signing_input = f'{header}.{body}'.encode('utf-8')
    sig = hmac.new(secret.encode('utf-8'), signing_input, hashlib.sha256).digest()
    return f'{header}.{body}.{_b64url(sig)}'


def _unsign_token(secret: str, token: str) -> Dict:
    parts = token.split('.')
    if len(parts) != 3:
        raise ValueError('token must have three segments')
    header_b64, body_b64, sig_b64 = parts
    signing_input = f'{header_b64}.{body_b64}'.encode('utf-8')
    expected = hmac.new(secret.encode('utf-8'), signing_input, hashlib.sha256).digest()
    provided = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected, provided):
        raise ValueError('signature verification failed')
    payload = json.loads(_b64url_decode(body_b64).decode('utf-8'))
    if not isinstance(payload, dict):
        raise ValueError('token payload must be a JSON object')
    return payload


class OidcStubProvider:
    '''Local test OIDC identity provider.

    Issues signed stub tokens and verifies them. Intended exclusively for test
    and local-development use. Never used by the production runtime.
    '''

    def __init__(
        self,
        issuer: str = TEST_ISSUER,
        secret: Optional[str] = None,
    ):
        self.issuer = issuer
        # Test-only signing secret. Deliberately not a production credential.
        self._secret = secret or 'test-stub-secret-do-not-use-in-production'

    def issue_token(
        self,
        user_id: str,
        organization_id: str,
        org_role: str = 'member',
        project_roles: Optional[Dict[str, Set[str]]] = None,
        ttl_seconds: int = 3600,
    ) -> str:
        '''Issue a signed stub bearer token for a synthetic identity.'''
        now = int(time.time())
        payload: Dict = {
            'iss': self.issuer,
            'sub': str(user_id),
            'org': str(organization_id),
            'org_role': org_role,
            'project_roles': {
                str(k): sorted(v) for k, v in (project_roles or {}).items()
            },
            'iat': now,
            'exp': now + ttl_seconds,
            'jti': str(uuid.uuid4()),
        }
        return _sign_payload(self._secret, payload)

    def verify_token(self, token: str) -> Optional[UserContext]:
        '''Verify a stub token and return a :class:`UserContext`, or ``None``
        if the token is invalid, expired, or issued by a different issuer.'''
        try:
            payload = _unsign_token(self._secret, token)
        except ValueError:
            return None
        if payload.get('iss') != self.issuer:
            return None
        if int(time.time()) > int(payload.get('exp', 0)):
            return None
        return UserContext(
            user_id=str(payload['sub']),
            organization_id=str(payload['org']),
            org_role=str(payload.get('org_role', 'member')),
            project_roles={
                str(k): set(v) for k, v in payload.get('project_roles', {}).items()
            },
        )


def _authlib_jose():
    '''Import Authlib JOSE classes while suppressing its deprecation notice.'''
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        from authlib.jose import JsonWebKey, JsonWebToken, JoseError
    return JsonWebKey, JsonWebToken, JoseError


def _is_allowed_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if not parsed.netloc:
        return False
    if parsed.scheme == 'https':
        return True
    if parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}:
        return True
    return False


def _token_header(token: str) -> Dict[str, Any]:
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise ValueError('invalid token')
    parts = token.split('.')
    if len(parts) != 3 or not all(parts):
        raise ValueError('invalid token')
    try:
        header = json.loads(_b64url_decode(parts[0]).decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError('invalid token header') from exc
    if not isinstance(header, dict):
        raise ValueError('invalid token header')
    alg = header.get('alg')
    kid = header.get('kid')
    if not isinstance(alg, str) or alg not in APPROVED_JWT_ALGORITHMS:
        raise ValueError('unsupported token algorithm')
    if not isinstance(kid, str) or not kid:
        raise ValueError('token key id is required')
    return header


def _claims_to_context(claims: Dict[str, Any]) -> UserContext:
    subject = claims.get('sub')
    organization = claims.get('org', claims.get('organization_id'))
    if not isinstance(subject, str) or not subject:
        raise ValueError('token subject is required')
    if not isinstance(organization, str) or not organization:
        raise ValueError('token organization is required')
    org_role = claims.get('org_role', 'member')
    if org_role not in {'member', 'admin'}:
        raise ValueError('invalid organization role')
    project_roles = claims.get('project_roles') or {}
    if not isinstance(project_roles, dict):
        raise ValueError('invalid project roles')
    return UserContext(
        user_id=subject,
        organization_id=organization,
        org_role=org_role,
        project_roles=project_roles,
    )


class OidcJwtVerifier:
    '''Verify OIDC JWTs using JWKS from the configured issuer.'''

    def __init__(
        self,
        issuer: str,
        audience: str,
        jwks_uri: Optional[str] = None,
        timeout: float = 5.0,
    ):
        self.issuer = issuer.rstrip('/')
        self.audience = audience
        self.jwks_uri = jwks_uri
        self.timeout = max(0.5, float(timeout))
        self._discovered_jwks_uri: Optional[str] = None
        self._discovery_at = 0.0
        self._keyset: Any = None
        self._keyset_at = 0.0
        self._refresh_attempt_at = 0.0

    def _claims_options(self) -> Dict[str, Any]:
        return {
            'iss': {'essential': True, 'value': self.issuer},
            'aud': {'essential': True, 'value': self.audience},
            'exp': {'essential': True},
            'sub': {'essential': True},
        }

    def _filter_jwks(self, document: Any) -> Dict[str, Any]:
        if not isinstance(document, dict) or not isinstance(document.get('keys'), list):
            raise ValueError('invalid jwks document')
        keys = []
        for key in document['keys']:
            if not isinstance(key, dict):
                continue
            if key.get('use') not in (None, 'sig'):
                continue
            alg = key.get('alg')
            if alg is not None and alg not in APPROVED_JWT_ALGORITHMS:
                continue
            keys.append(key)
        if not keys:
            raise ValueError('jwks has no usable signing keys')
        return {'keys': keys}

    def _import_keyset(self, document: Any) -> Any:
        JsonWebKey, _, _ = _authlib_jose()
        return JsonWebKey.import_key_set(self._filter_jwks(document))

    def _discovery_jwks_uri(self, document: Any, fetch_time: float) -> str:
        if not isinstance(document, dict):
            raise ValueError('invalid discovery document')
        issuer = document.get('issuer')
        if not isinstance(issuer, str) or issuer.rstrip('/') != self.issuer:
            raise ValueError('discovery issuer mismatch')
        uri = document.get('jwks_uri')
        if not isinstance(uri, str) or not _is_allowed_url(uri):
            raise ValueError('invalid jwks uri')
        self._discovered_jwks_uri = uri
        self._discovery_at = fetch_time
        return uri

    def _resolve_jwks_uri(self, document: Any, fetch_time: float) -> str:
        if self.jwks_uri:
            return self.jwks_uri
        return self._discovery_jwks_uri(document, fetch_time)

    def _cached_or_discovery_uri(self) -> Optional[str]:
        if self.jwks_uri:
            return self.jwks_uri
        if (
            self._discovered_jwks_uri
            and time.monotonic() - self._discovery_at < DISCOVERY_CACHE_SECONDS
        ):
            return self._discovered_jwks_uri
        return None

    def _can_refresh(self, force: bool) -> bool:
        if not force:
            return True
        if self._keyset is None:
            return True
        return (
            time.monotonic() - self._refresh_attempt_at
            >= JWKS_REFRESH_COOLDOWN_SECONDS
        )

    def _store_keyset(self, keyset: Any, now: float, *, forced: bool) -> Any:
        self._keyset = keyset
        self._keyset_at = now
        if forced:
            self._refresh_attempt_at = now
        return keyset

    def _verify_claims(self, token: str, keyset: Any, alg: str, kid: str) -> UserContext:
        _, JsonWebToken, _ = _authlib_jose()
        key = keyset.find_by_kid(kid)
        if key is None:
            raise ValueError('unknown key id')
        jwt = JsonWebToken([alg])
        claims = jwt.decode(
            token, key, claims_options=self._claims_options(),
        )
        claims.validate()
        return _claims_to_context(dict(claims))

    def _get_keyset_sync(self, *, force: bool = False) -> Any:
        now = time.monotonic()
        if (
            not force
            and self._keyset is not None
            and now - self._keyset_at < JWKS_CACHE_SECONDS
        ):
            return self._keyset
        if not self._can_refresh(force):
            return self._keyset
        if force:
            self._refresh_attempt_at = now
        with httpx.Client(
            timeout=self.timeout, trust_env=False, follow_redirects=False,
        ) as client:
            uri = self._cached_or_discovery_uri()
            if uri is None:
                discovery_url = self.issuer + '/.well-known/openid-configuration'
                if not _is_allowed_url(discovery_url):
                    raise ValueError('invalid discovery url')
                response = client.get(discovery_url, headers={'Accept': 'application/json'})
                response.raise_for_status()
                if len(response.content) > MAX_RESPONSE_BYTES:
                    raise ValueError('discovery response too large')
                uri = self._resolve_jwks_uri(response.json(), time.monotonic())
            if not _is_allowed_url(uri):
                raise ValueError('invalid jwks uri')
            response = client.get(uri, headers={'Accept': 'application/json'})
            response.raise_for_status()
            if len(response.content) > MAX_RESPONSE_BYTES:
                raise ValueError('jwks response too large')
            keyset = self._import_keyset(response.json())
        return self._store_keyset(keyset, time.monotonic(), forced=force)

    async def _get_keyset_async(self, *, force: bool = False) -> Any:
        now = time.monotonic()
        if (
            not force
            and self._keyset is not None
            and now - self._keyset_at < JWKS_CACHE_SECONDS
        ):
            return self._keyset
        if not self._can_refresh(force):
            return self._keyset
        if force:
            self._refresh_attempt_at = now
        async with httpx.AsyncClient(
            timeout=self.timeout, trust_env=False, follow_redirects=False,
        ) as client:
            uri = self._cached_or_discovery_uri()
            if uri is None:
                discovery_url = self.issuer + '/.well-known/openid-configuration'
                if not _is_allowed_url(discovery_url):
                    raise ValueError('invalid discovery url')
                response = await client.get(
                    discovery_url, headers={'Accept': 'application/json'},
                )
                response.raise_for_status()
                if len(response.content) > MAX_RESPONSE_BYTES:
                    raise ValueError('discovery response too large')
                uri = self._resolve_jwks_uri(response.json(), time.monotonic())
            if not _is_allowed_url(uri):
                raise ValueError('invalid jwks uri')
            response = await client.get(uri, headers={'Accept': 'application/json'})
            response.raise_for_status()
            if len(response.content) > MAX_RESPONSE_BYTES:
                raise ValueError('jwks response too large')
            keyset = self._import_keyset(response.json())
        return self._store_keyset(keyset, time.monotonic(), forced=force)

    def verify_token(self, token: str) -> Optional[UserContext]:
        '''Synchronously verify a raw JWT and return a user context or None.'''
        try:
            header = _token_header(token)
            keyset = self._get_keyset_sync()
            try:
                return self._verify_claims(token, keyset, header['alg'], header['kid'])
            except ValueError:
                if not self._can_refresh(True):
                    return None
                keyset = self._get_keyset_sync(force=True)
                return self._verify_claims(token, keyset, header['alg'], header['kid'])
        except Exception:
            return None

    async def verify_token_async(self, token: str) -> Optional[UserContext]:
        '''Asynchronously verify a raw JWT and return a user context or None.'''
        try:
            header = _token_header(token)
            keyset = await self._get_keyset_async()
            try:
                return self._verify_claims(token, keyset, header['alg'], header['kid'])
            except ValueError:
                if not self._can_refresh(True):
                    return None
                keyset = await self._get_keyset_async(force=True)
                return self._verify_claims(token, keyset, header['alg'], header['kid'])
        except Exception:
            return None


def _production_config_tuple() -> Optional[Tuple[str, str, Optional[str], float]]:
    issuer = (settings.OIDC_ISSUER or '').strip().rstrip('/')
    audience = (settings.OIDC_CLIENT_ID or '').strip()
    jwks_uri = (getattr(settings, 'OIDC_JWKS_URI', '') or '').strip() or None
    timeout = float(getattr(settings, 'OIDC_HTTP_TIMEOUT_SECONDS', 5.0))
    if not issuer or not audience:
        return None
    if issuer == 'UNCONFIGURED' or audience == 'UNCONFIGURED':
        return None
    if not _is_allowed_url(issuer):
        return None
    if jwks_uri and not _is_allowed_url(jwks_uri):
        return None
    return issuer, audience, jwks_uri, timeout


def get_production_verifier() -> Optional[OidcJwtVerifier]:
    '''Return the configured production verifier, or None when OIDC is not configured.'''
    global _production_verifier, _production_config
    config = _production_config_tuple()
    if config is None:
        return None
    if config != _production_config or _production_verifier is None:
        _production_config = config
        _production_verifier = OidcJwtVerifier(
            issuer=config[0], audience=config[1],
            jwks_uri=config[2], timeout=config[3],
        )
    return _production_verifier


def configure_oidc_verifier(provider: Optional[OidcStubProvider]) -> None:
    '''Test-only injection of an OIDC verifier.

    Call this only from test setup. Production uses get_production_verifier().
    '''
    global _oidc_verifier
    _oidc_verifier = provider


def verify_token_via_oidc(token: str) -> Optional[UserContext]:
    '''Verify a raw bearer token through the configured verifier.

    The test verifier wins when explicitly configured. Otherwise the production
    verifier is used if OIDC settings are configured. Returns ``None`` when no
    verifier is available (fail-closed).
    '''
    if _oidc_verifier is not None:
        return _oidc_verifier.verify_token(token)
    verifier = get_production_verifier()
    if verifier is None:
        return None
    return verifier.verify_token(token)


async def verify_token_via_oidc_async(token: str) -> Optional[UserContext]:
    '''Asynchronously verify a raw bearer token through the configured verifier.'''
    if _oidc_verifier is not None:
        return _oidc_verifier.verify_token(token)
    verifier = get_production_verifier()
    if verifier is None:
        return None
    return await verifier.verify_token_async(token)
