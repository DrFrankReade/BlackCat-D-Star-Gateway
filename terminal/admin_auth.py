"""Management authentication, loopback restriction and write authorization."""

import asyncio
import base64
from collections import deque
import hmac
import ipaddress
import os
import secrets
import time

from aiohttp import web
import jwt

from .config import atomic


ROLE = web.RequestKey("role", str)
ACTOR = web.RequestKey("actor", str)


def oidc_verifier():
    issuer = os.environ.get("OIDC_ISSUER")
    if not issuer:
        return None

    jwks = os.environ["OIDC_JWKS_URL"]
    if not issuer.startswith("https://") or not jwks.startswith("https://"):
        raise ValueError("OIDC requires HTTPS")
    keys = jwt.PyJWKClient(jwks, timeout=4)
    audience = os.environ["OIDC_AUDIENCE"]

    def verify(token):
        key = keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["sub", "exp", "iat", "iss", "aud"]},
        )
        groups = claims.get("groups", [])
        for role in ("admin", "operator", "viewer"):
            if isinstance(groups, list) and "dstar-" + role in groups:
                return role, claims["sub"]
        raise ValueError("No gateway role")

    return verify


def basic_user(method, encoded, passwords):
    if method.lower() != "basic":
        raise ValueError("Unsupported authorization scheme")
    user, secret = base64.b64decode(encoded, validate=True).decode("ascii").split(":", 1)
    if user not in passwords or not hmac.compare_digest(passwords[user], secret):
        raise ValueError("Invalid credentials")
    return user


def security_middleware(g, assets=()):
    failures = deque(maxlen=30)
    verify = oidc_verifier()
    passwords = {}
    for role in ("admin", "operator", "viewer"):
        path = g.state / (role + ".token")
        if not path.exists():
            atomic(path, secrets.token_urlsafe(32).encode())
        token = path.read_text().strip()
        if not token or not token.isascii():
            raise ValueError(f"Invalid {role} token file")
        passwords[role] = token

    async def authorize(request):
        now = time.monotonic()
        while failures and failures[0] < now - 60:
            failures.popleft()
        if len(failures) >= 30:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        try:
            method, encoded = request.headers.get("Authorization", "").split()
            if method.lower() == "bearer" and verify:
                user, actor = await asyncio.to_thread(verify, encoded)
            else:
                user = basic_user(method, encoded, passwords)
                actor = user
        except (ValueError, UnicodeError, jwt.PyJWTError):
            failures.append(now)
            raise web.HTTPUnauthorized(
                headers={"WWW-Authenticate": 'Basic realm="Black Cat D-Star Gateway"'}
            )
        origin = os.environ.get("ADMIN_ORIGIN") if method.lower() == "bearer" else None
        if request.method == "POST" and (
            user == "viewer"
            or request.headers.get("Origin") != (origin or f"{request.scheme}://{request.host}")
        ):
            raise web.HTTPForbidden()
        request[ROLE], request[ACTOR] = user, actor

    @web.middleware
    async def security(request, handler):
        if not request.remote or not ipaddress.ip_address(request.remote).is_loopback:
            raise web.HTTPForbidden(text="Use the loopback management endpoint or an SSH tunnel.")
        if request.path == "/status" and request.method in ("GET", "HEAD"):
            await g.refresh()
            state = g.status()
            # The station health probe is intentionally accessible before admin login.
            state["last"] = {"ready": g.last.get("ready")}
            state.pop("sessions")
            state.pop("counts")
            return web.json_response(state)
        await authorize(request)
        try:
            if request.path not in assets:
                await g.refresh()
            response = await handler(request)
        except (KeyError, ValueError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        except OSError as exc:
            raise web.HTTPServiceUnavailable(text="Station service unavailable.") from exc
        return response

    return security
