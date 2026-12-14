"""Dashboard account management for super admins."""

from dash import ClientsideFunction, Input, Output, dcc, html


SETTINGS_PATH = "/dash-financial-report/settings"
USERS_PATH = f"{SETTINGS_PATH}/users"


def settings_link(label, path):
    return dcc.Link(label, href=path, className="settings-heading-link")


def access_denied():
    return html.Div(
        html.Header(
            [
                html.H1("Access denied"),
                html.P("Only super admins can manage dashboard accounts."),
                settings_link("Back to Settings", SETTINGS_PATH),
            ],
            className="settings-heading",
        ),
        className="page settings-page",
    )


def create_layout():
    return html.Div(
        [
            html.Header(
                [
                    html.H1("Users"),
                    html.P("Manage dashboard access and account expiry."),
                    settings_link("Back to Settings", SETTINGS_PATH),
                ],
                className="settings-heading",
            ),
            html.Div(id="users-notice", className="settings-save-message", role="status"),
            html.Div(
                [
                    html.Section(
                        [
                            html.Header(
                                [
                                    html.H2("Dashboard accounts", id="users-list-title"),
                                    html.Button(
                                        "Add user", type="button", id="users-add",
                                        className="btn settings-save-primary", disabled=True,
                                    ),
                                ],
                                className="users-card-header users-actions",
                            ),
                            html.Div(
                                [
                                    html.P("Loading users…", id="users-list-status", role="status"),
                                    html.Ul(id="users-list", className="users-list"),
                                    html.Button(
                                        "Retry", type="button", id="users-retry",
                                        className="btn", hidden=True,
                                    ),
                                ],
                                className="users-card-body users-actions",
                            ),
                        ],
                        className="users-card",
                        **{"aria-labelledby": "users-list-title"},
                    ),
                    html.Section(
                        [
                            html.Header(
                                html.H2("Add user", id="users-editor-title"),
                                className="users-card-header",
                            ),
                            html.Form(
                                [
                                    html.Div(
                                        [
                                            html.Label("Username", htmlFor="users-username"),
                                            html.Div(id="users-username-field"),
                                        ],
                                        className="users-field",
                                    ),
                                    html.Div(
                                        [
                                            html.Label("Password", htmlFor="users-password", id="users-password-label"),
                                            html.Div(id="users-password-field"),
                                            html.P(
                                                "Password is required.",
                                                id="users-password-help",
                                            ),
                                        ],
                                        className="users-field",
                                    ),
                                    html.Div(
                                        [
                                            html.Label("Expires at", htmlFor="users-expiry"),
                                            html.Div(id="users-expiry-field"),
                                            html.P(
                                                "China Standard Time (UTC+8). Leave blank for no expiry.",
                                                id="users-expiry-help",
                                            ),
                                        ],
                                        className="users-field",
                                    ),
                                    html.Div(
                                        [
                                            html.Label("Account enabled", htmlFor="users-enabled"),
                                            html.Span(id="users-enabled-field"),
                                        ],
                                        id="users-enabled-option",
                                        className="users-checkbox",
                                        hidden=True,
                                    ),
                                    html.P(id="users-form-error", role="alert"),
                                    html.Div(
                                        [
                                            html.Button(
                                                "Save user", type="submit", id="users-save",
                                                className="btn settings-save-primary",
                                            ),
                                            html.Button(
                                                "Cancel", type="button", id="users-cancel",
                                                className="btn",
                                            ),
                                        ],
                                        className="users-actions",
                                    ),
                                ],
                                id="users-form", className="users-card-body users-form",
                                method="post", autoComplete="off",
                            ),
                        ],
                        className="users-card users-editor",
                        id="users-editor", hidden=True,
                        **{"aria-labelledby": "users-editor-title"},
                    ),
                ],
                className="users-workspace",
            ),
            html.Dialog(
                [
                    html.H2("Delete account?", id="users-delete-title"),
                    html.P(
                        [
                            html.Strong(id="users-delete-username"),
                            " will lose dashboard access. Active sessions will end.",
                        ],
                        id="users-delete-description",
                    ),
                    html.P(id="users-delete-error", role="alert"),
                    html.Div(
                        [
                            html.Button("Cancel", id="users-delete-cancel", type="button", className="btn"),
                            html.Button(
                                "Delete user", id="users-delete-confirm", type="button",
                                className="btn users-delete users-delete-confirm",
                            ),
                        ],
                        className="users-actions",
                    ),
                ],
                id="users-delete-dialog", className="users-dialog",
                **{
                    "aria-labelledby": "users-delete-title",
                    "aria-describedby": "users-delete-description",
                },
            ),
        ],
        id="users-page", className="page settings-page users-page",
    )


def register_callbacks(app):
    app.clientside_callback(
        ClientsideFunction(namespace="reportUsers", function_name="mount"),
        Output("users-page", "data-mounted"),
        Input("users-page", "id"),
    )
