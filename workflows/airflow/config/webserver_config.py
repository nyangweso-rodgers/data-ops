# config/webserver_config.py
"""
Web UI authentication (Flask AppBuilder), read by the webserver from
AIRFLOW__WEBSERVER__CONFIG_FILE (docker-compose-airflow.base.yml). Without that
setting Airflow generates its own copy at $AIRFLOW_HOME/webserver_config.py,
inside the container and outside version control.

Current setup: users live in Airflow's metadata database (AUTH_DB), created with
`airflow users create`. To move to single sign-on, switch AUTH_TYPE and fill in
the provider block below - credentials from env vars, never in this file.

Airflow 3: this file is read by the FAB auth manager via [fab] config_file instead.
"""

import os

from flask_appbuilder.security.manager import AUTH_DB  # AUTH_OAUTH, AUTH_LDAP for SSO

basedir = os.path.abspath(os.path.dirname(__file__))

WTF_CSRF_ENABLED = True  # CSRF protection on UI forms
WTF_CSRF_TIME_LIMIT = None  # Token valid for the whole session

AUTH_TYPE = AUTH_DB
# AUTH_ROLE_PUBLIC is unset on purpose: anonymous visitors see nothing.

# ---------------------------------------------------------------------------
# Single sign-on (example: Google). To enable: AUTH_TYPE = AUTH_OAUTH,
# set the env vars in .env, and pass them through in the compose file.
# ---------------------------------------------------------------------------
# AUTH_USER_REGISTRATION = True            # Create the Airflow user on first login
# AUTH_USER_REGISTRATION_ROLE = "Viewer"   # Least privilege; promote in Security → List Users
# OAUTH_PROVIDERS = [{
#     "name": "google",
#     "icon": "fa-google",
#     "token_key": "access_token",
#     "remote_app": {
#         "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"],
#         "client_secret": os.environ["GOOGLE_OAUTH_CLIENT_SECRET"],
#         "api_base_url": "https://www.googleapis.com/oauth2/v2/",
#         "client_kwargs": {"scope": "openid email profile"},
#         "access_token_url": "https://oauth2.googleapis.com/token",
#         "authorize_url": "https://accounts.google.com/o/oauth2/auth",
#         "request_token_url": None,
#     },
# }]
