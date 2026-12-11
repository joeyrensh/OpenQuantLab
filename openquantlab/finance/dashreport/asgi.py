"""Shared ASGI setup and signed Dash login for the production and local apps."""

import configparser
import os
from contextvars import ContextVar
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import HTTPConnection
from werkzeug.security import check_password_hash

from finance import FINANCE_ROOT

_SESSION_SECONDS = 24 * 60 * 60
_COOKIE = "openquantlab_session"
_SECRET = os.getenv("OPENQUANT_DASH_SECRET_KEY") or os.urandom(32)
_SIGNER = URLSafeTimedSerializer(_SECRET, salt="openquantlab-dash-session")
_session = ContextVar("openquantlab_dash_session", default=None)
_LOGIN_PATH = "/dash-financial-report/_session"


def _read_session(cookie):
    if cookie:
        try:
            return _SIGNER.loads(cookie, max_age=_SESSION_SECONDS)
        except BadSignature:
            pass
    return {}


def session_role():
    return _read_session(_session.get()).get("role")


class DashSessionMiddleware:
    """Carry the signed cookie into callbacks entered through HTTP or WebSocket."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        if scope["type"] == "websocket":
            origin = connection.headers.get("origin")
            # Browsers send Origin for a WebSocket upgrade, including requests
            # that might otherwise carry an authenticated Dash cookie.
            if origin and urlsplit(origin).netloc != connection.headers.get("host"):
                await send({"type": "websocket.close", "code": 1008})
                return
        token = _session.set(connection.cookies.get(_COOKIE))
        try:
            await self.app(scope, receive, send)
        finally:
            _session.reset(token)


class Credentials(BaseModel):
    username: str
    password: str


def make_server():
    server = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    server.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
    server.add_middleware(DashSessionMiddleware)
    config = configparser.ConfigParser()
    config.read(FINANCE_ROOT / "dashreport" / "login.ini")

    @server.get(_LOGIN_PATH)
    def session_status():
        return JSONResponse(
            {"logged_in": session_role() is not None},
            headers={"Cache-Control": "no-store"},
        )

    @server.post(_LOGIN_PATH)
    def login(credentials: Credentials, request: Request):
        # Password submission and Set-Cookie use HTTP. Reloading the page after
        # login opens a WebSocket authenticated by the newly signed cookie.
        role = next(
            (
                role for section, role in (("superadmin", "admin"), ("credentials", "user"))
                if (digest := config.get(section, credentials.username, fallback=None))
                and check_password_hash(digest, credentials.password)
            ),
            None,
        )
        response = JSONResponse(
            {"logged_in": role is not None},
            status_code=200 if role else 401,
            headers={"Cache-Control": "no-store"},
        )
        if role is None:
            response.delete_cookie(_COOKIE)
        else:
            response.set_cookie(
                _COOKIE,
                _SIGNER.dumps({"role": role, "sid": uuid4().hex}),
                max_age=_SESSION_SECONDS,
                httponly=True,
                secure=request.url.scheme == "https",
                samesite="lax",
            )
        return response

    chat_enabled = os.getenv("OPENQUANT_MOBILE_CHAT_ENABLED")
    if chat_enabled is None:
        chat_enabled = dotenv_values(
            FINANCE_ROOT.parent / ".env", interpolate=False
        ).get("OPENQUANT_MOBILE_CHAT_ENABLED")
    if chat_enabled == "1":
        from finance.dashreport.chat import register_mobile_chat

        register_mobile_chat(server, lambda: _read_session(_session.get()))
    return server


def register_login(app):
    from dash import Input, Output, State

    app.clientside_callback(
        """
        async function(clicks, username, password) {
            const endpoint = '/dash-financial-report/_session';
            const options = clicks
                ? {method: 'POST', headers: {'Content-Type': 'application/json'},
                   body: JSON.stringify({username: username || '', password: password || ''})}
                : {};
            try {
                const response = await fetch(endpoint, options);
                if (clicks && response.ok) {
                    window.location.reload();
                    return Array(4).fill(window.dash_clientside.no_update);
                }
                const authenticated = response.ok && (await response.json()).logged_in;
                const error = clicks && !authenticated
                    ? {namespace: 'dash_html_components', type: 'Div',
                       props: {children: 'Invalid username or password', style: {color: 'red'}}}
                    : '';
                return [error, {display: authenticated ? 'none' : 'flex'},
                        {display: authenticated ? 'block' : 'none'}, authenticated];
            } catch {
                return ['Unable to check login status', {display: 'flex'}, {display: 'none'}, false];
            }
        }
        """,
        Output("output-state", "children"),
        Output("login-page", "style"),
        Output("main-page", "style"),
        Output("auth-checked", "data"),
        Input("login-button", "n_clicks"),
        State("username", "value"),
        State("password", "value"),
    )
