"""Guard for a public deploy of the web app (the Lightsail box behind Caddy).

APP_PUBLIC=1 turns it on; the Mac dev servers leave it off and keep their behaviour.
- Sign-up is closed: /api/auth/register and /api/auth/challenge answer 403 (ALLOW_REGISTRATION=1 opens them).
- Every /api request that is not a read (GET, HEAD, OPTIONS) needs a valid access token, except log-in, token
  refresh and log-out. This puts the backtest and simulation runs behind the sign-in, so a stranger cannot fill
  the box CPU that the recorders and the bots use.
Routes that already use @require_auth keep their own checks (a user changes only their own bots).
"""

import os

from flask import g, jsonify, request

READ_METHODS = {"GET", "HEAD", "OPTIONS"}
SIGN_UP = {"/api/auth/register", "/api/auth/challenge"}
OPEN_WRITES = {"/api/auth/login", "/api/auth/refresh", "/api/auth/logout"}


def _token_user():
    header = request.headers.get("Authorization", "")
    kind, _, token = header.partition(" ")
    if kind.lower() != "bearer" or not token:
        return None
    from _services.auth_service import auth_service
    return auth_service.get_user_from_token(token)


def install_public_guard(app):
    if os.getenv("APP_PUBLIC", "") != "1":
        return
    allow_sign_up = os.getenv("ALLOW_REGISTRATION", "") == "1"

    @app.before_request
    def public_guard():
        path = request.path.rstrip("/")
        if not path.startswith("/api/"):
            return None
        if path in SIGN_UP and not allow_sign_up:
            return jsonify({"error": "Sign-up is closed on this server"}), 403
        if request.method in READ_METHODS or path in OPEN_WRITES or path in SIGN_UP:
            return None
        user = _token_user()
        if not user:
            return jsonify({"error": "Sign in to do this", "message": "A valid access token is required"}), 401
        g.current_user = user
        return None
