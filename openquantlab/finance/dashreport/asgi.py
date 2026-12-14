"""Shared ASGI setup and Dash accounts for the production and local apps."""

import os
from collections import OrderedDict, deque
from contextvars import ContextVar
from threading import Lock
from time import monotonic, time
from urllib.parse import urlsplit

from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import HTTPConnection

from finance import FINANCE_ROOT
from finance.dashreport.accounts import AccountStore, SESSION_SECONDS

_COOKIE = "openquantlab_session"
_session = ContextVar("openquantlab_dash_session", default=None)
_LOGIN_PATH = "/dash-financial-report/_session"
_USERS_PATH = "/dash-financial-report/_users"
_NO_STORE = {"Cache-Control": "no-store"}


def session_claims():
    context = _session.get()
    return context[0].session(context[1]) if context else {}


def session_role():
    return session_claims().get("role")


def same_origin(connection):
    try:
        origin = urlsplit(connection.headers.get("origin", ""))
    except ValueError:
        return False
    scheme = "https" if connection.scope["scheme"] in {"https", "wss"} else "http"
    return origin.scheme == scheme and origin.netloc == connection.headers.get("host")


class LoginAttempts:
    def __init__(self):
        self.lock = Lock()
        self.clients = OrderedDict()

    def allow(self, client):
        now = monotonic()
        with self.lock:
            times = self.clients.setdefault(client, deque())
            self.clients.move_to_end(client)
            if len(self.clients) > 4096:
                self.clients.popitem(last=False)
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) >= 10:
                return False
            times.append(now)
            return True


class DashSessionMiddleware:
    """Validate the current account at each Dash WebSocket callback boundary."""

    def __init__(self, app, accounts):
        self.app = app
        self.accounts = accounts

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        sid = connection.cookies.get(_COOKIE)
        token = _session.set((self.accounts, sid))
        try:
            if scope["type"] == "websocket":
                await self.websocket(connection, receive, send)
            elif scope["method"] == "POST" and scope["path"] == "/_dash-update-component" and not (
                await run_in_threadpool(session_claims)
            ):
                await JSONResponse({"detail": "Sign in to continue."}, status_code=401)(scope, receive, send)
            else:
                await self.app(scope, receive, send)
        finally:
            _session.reset(token)

    async def websocket(self, connection, receive, send):
        close = {"type": "websocket.close", "code": 1008}
        if (connection.headers.get("origin") and not same_origin(connection)) or not (
            await run_in_threadpool(session_claims)
        ):
            await send(close)
            return

        closed = False

        async def checked_send(message):
            nonlocal closed
            if message["type"] == "websocket.send" and not await run_in_threadpool(session_claims):
                message = close
            if not closed:
                closed = message["type"] == "websocket.close"
                await send(message)

        async def checked_receive():
            message = await receive()
            if message["type"] == "websocket.receive" and not await run_in_threadpool(session_claims):
                await checked_send(close)
                return {"type": "websocket.disconnect", "code": 1008}
            return message

        await self.app(connection.scope, checked_receive, checked_send)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=128)
    password: str = Field(max_length=1024)


class CreateUser(Credentials):
    expires_at: AwareDatetime | None = None


class UpdateUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=128)
    password: str | None = Field(default=None, max_length=1024)
    expires_at: AwareDatetime | None
    enabled: bool


def make_server():
    accounts = AccountStore()
    attempts = LoginAttempts()
    server = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    server.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
    server.add_middleware(DashSessionMiddleware, accounts=accounts)
    private_forms = {_LOGIN_PATH, _USERS_PATH}

    @server.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        path = request.url.path
        if path in private_forms or path.startswith(_USERS_PATH + "/"):
            return JSONResponse({"detail": "Check the account fields and expiry time."}, status_code=422,
                                headers=_NO_STORE)
        return await request_validation_exception_handler(request, error)

    def require_admin():
        role = session_role()
        if not role:
            raise HTTPException(401, "Sign in to continue.")
        if role != "admin":
            raise HTTPException(403, "Only super admins can manage users.")

    @server.get(_LOGIN_PATH)
    def session_status():
        return JSONResponse(
            {"logged_in": session_role() is not None},
            headers=_NO_STORE,
        )

    @server.post(_LOGIN_PATH)
    def login(credentials: Credentials, request: Request):
        if request.headers.get("origin") and not same_origin(request):
            raise HTTPException(403, "Invalid request origin.")
        if not attempts.allow(request.client.host if request.client else ""):
            raise HTTPException(429, "Too many sign-in attempts. Try again in a minute.",
                                headers={"Retry-After": "60", **_NO_STORE})
        session = accounts.authenticate(credentials.username, credentials.password)
        response = JSONResponse(
            {"logged_in": session is not None},
            status_code=200 if session else 401,
            headers=_NO_STORE,
        )
        if session:
            accounts.revoke_session(request.cookies.get(_COOKIE))
            response.set_cookie(
                _COOKIE,
                session["sid"],
                max_age=max(0, min(SESSION_SECONDS, int(session["session_expires_at"] - time()))),
                httponly=True,
                secure=request.url.scheme == "https",
                samesite="lax",
            )
        return response

    @server.delete(_LOGIN_PATH)
    def logout(request: Request):
        if not same_origin(request):
            raise HTTPException(403, "Invalid request origin.")
        accounts.revoke_session(request.cookies.get(_COOKIE))
        response = JSONResponse({"logged_in": False}, headers=_NO_STORE)
        response.delete_cookie(_COOKIE, secure=request.url.scheme == "https", httponly=True, samesite="lax")
        return response

    @server.get(_USERS_PATH)
    def list_users():
        require_admin()
        return JSONResponse({"users": accounts.list_users()}, headers=_NO_STORE)

    @server.post(_USERS_PATH, status_code=201)
    def create_user(value: CreateUser, request: Request):
        require_admin()
        if not same_origin(request):
            raise HTTPException(403, "Invalid request origin.")
        try:
            user = accounts.create_user(**value.model_dump())
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return JSONResponse({"user": user}, status_code=201, headers=_NO_STORE)

    @server.put(_USERS_PATH + "/{user_id}")
    def update_user(user_id: str, value: UpdateUser, request: Request):
        require_admin()
        if not same_origin(request):
            raise HTTPException(403, "Invalid request origin.")
        try:
            user = accounts.update_user(user_id, **value.model_dump())
        except LookupError:
            raise HTTPException(404, "User not found.") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return JSONResponse({"user": user}, headers=_NO_STORE)

    @server.delete(_USERS_PATH + "/{user_id}")
    def delete_user(user_id: str, request: Request):
        require_admin()
        if not same_origin(request):
            raise HTTPException(403, "Invalid request origin.")
        try:
            accounts.delete_user(user_id)
        except LookupError:
            raise HTTPException(404, "User not found.") from None
        return JSONResponse({"deleted": True}, headers=_NO_STORE)

    chat_enabled = os.getenv("OPENQUANT_MOBILE_CHAT_ENABLED")
    if chat_enabled is None:
        chat_enabled = dotenv_values(
            FINANCE_ROOT.parent / ".env", interpolate=False
        ).get("OPENQUANT_MOBILE_CHAT_ENABLED")
    if chat_enabled == "1":
        from finance.dashreport.chat import ACCOUNT_CONFIRM_PATH, register_mobile_chat

        private_forms.add(ACCOUNT_CONFIRM_PATH)
        register_mobile_chat(server, session_claims)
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
                       props: {children: response.status === 429
                           ? 'Too many sign-in attempts. Try again in a minute.'
                           : 'Invalid username or password', style: {color: 'red'}}}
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
    app.clientside_callback(
        """
        async function(clicks) {
            if (!clicks) return window.dash_clientside.no_update;
            try {
                const response = await fetch('/dash-financial-report/_session', {method: 'DELETE'});
                if (response.ok) {
                    window.location.reload();
                    return window.dash_clientside.no_update;
                }
            } catch {
                // Keep the page open so the user can retry.
            }
            return 'Unable to sign out. Try again.';
        }
        """,
        Output("settings-logout-status", "children"),
        Input("settings-logout", "n_clicks"),
        prevent_initial_call=True,
    )
