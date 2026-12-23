"""Google OAuth (Desktop app flow) for the Drive API.

Scopes are staged on purpose:
- READONLY_SCOPE for audit/plan phases (this module's default)
- FULL_SCOPE only for the future apply/undo phases

`drive.file` scope is NOT enough: it only covers files this app created,
not your existing Drive files.
"""
import os

READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FULL_SCOPE = "https://www.googleapis.com/auth/drive"

SETUP_INSTRUCTIONS = """\
Missing Google credentials. One-time setup (~10 minutes):

1. Go to https://console.cloud.google.com/ and create a project
   (e.g. "drive-organizer").
2. APIs & Services -> Library -> enable "Google Drive API".
3. APIs & Services -> OAuth consent screen:
   - User type: External (if asked), app name anything,
     add your own Google account as a Test user.
4. APIs & Services -> Credentials -> Create Credentials ->
   OAuth client ID -> Application type: "Desktop app".
5. Download the JSON and save it as `credentials.json`
   in the project root (next to requirements.txt).
   It is gitignored - never commit or share it.
6. Re-run the inventory command; a browser window will open
   once for you to approve read-only access. Later runs reuse
   token.json automatically.
"""


class MissingCredentialsError(FileNotFoundError):
    pass


def granted_scopes(token_path):
    """Scopes actually granted in token.json (never prints the token itself)."""
    try:
        import json

        with open(token_path, encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("scopes") or [])
    except Exception:
        return set()


def needs_new_flow(requested, granted, valid):
    """True unless we hold a valid token covering every requested scope.

    Note: Credentials.has_scopes() is unreliable here - the object is
    constructed with the *requested* scopes, so it reports them present
    even when Google only granted read-only.
    The full `drive` scope also satisfies a `drive.readonly` request.
    """
    granted = set(granted)
    if FULL_SCOPE in granted:
        granted.add(READONLY_SCOPE)
    return (not valid) or not set(requested).issubset(granted)


def get_service(scopes=None, credentials_path="credentials.json", token_path="token.json",
                account=None, accounts_path="accounts.yaml", config_path="config.yaml"):
    """Return an authorized Drive v3 service object.

    With account=..., credentials/token paths come from the account
    registry (accounts.yaml); explicit paths still win otherwise.
    """
    scopes = list(scopes or [READONLY_SCOPE])
    if account:
        from .accounts import get_account, load_registry

        entry = get_account(
            account, load_registry(accounts_path=accounts_path, config_path=config_path)
        )
        credentials_path = entry["credentials_path"]
        token_path = entry["token_path"]

    if not os.path.exists(credentials_path) and not os.path.exists(token_path):
        raise MissingCredentialsError(SETUP_INSTRUCTIONS)

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if os.path.exists(token_path):
        granted_before = granted_scopes(token_path)
        # Load with the scopes actually granted: refreshing with a wider
        # requested scope than granted fails with invalid_scope.
        creds = Credentials.from_authorized_user_file(
            token_path, sorted(granted_before) or scopes
        )
        covered = not needs_new_flow(scopes, granted_before, True)
        if covered and creds and not creds.valid and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None  # fall through to a fresh browser flow

    granted = granted_scopes(token_path) if creds else set()
    if not creds or needs_new_flow(scopes, granted, creds.valid):
        if not os.path.exists(credentials_path):
            raise MissingCredentialsError(
                "token.json exists but is invalid/expired and credentials.json "
                "is missing.\n" + SETUP_INSTRUCTIONS
            )
        flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
        creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def get_service_for_account(account, scopes=None, accounts_path="accounts.yaml",
                            config_path="config.yaml"):
    """Authorized Drive service for a named account in the registry."""
    return get_service(
        scopes=scopes, account=account,
        accounts_path=accounts_path, config_path=config_path,
    )
