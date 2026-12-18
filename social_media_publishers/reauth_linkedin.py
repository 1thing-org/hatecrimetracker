#!/usr/bin/env python3
"""Interactive LinkedIn OAuth re-authorization helper.

Uses only the Python standard library + `gcloud` CLI (no pip packages needed):
1. Reads `client_id`, `client_secret`, and `redirect_uri` from GCP Secret Manager
   (`1thing_linkedin_credential`).
2. Opens the LinkedIn OAuth consent URL in your browser (scope: `w_organization_social`).
3. Captures the callback `code` automatically on localhost (or accepts a pasted URL).
4. Exchanges the code for a fresh `access_token` (and `refresh_token`, if granted).
5. Saves the updated credentials as a new version in GCP Secret Manager.

Usage:
    python3 social_media_publishers/reauth_linkedin.py
"""

import argparse
import http.server
import json
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

DEFAULT_PROJECT = "hate-crime-tracker"
DEFAULT_SECRET = "1thing_linkedin_credential"
DEFAULT_SCOPE = "w_organization_social"
AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"


def read_secret(project: str, secret: str) -> dict:
    cmd = [
        "gcloud",
        "secrets",
        "versions",
        "access",
        "latest",
        f"--secret={secret}",
        f"--project={project}",
    ]
    raw = subprocess.check_output(cmd, text=True)
    return json.loads(raw)


def write_secret(project: str, secret: str, payload: dict) -> None:
    cmd = [
        "gcloud",
        "secrets",
        "versions",
        "add",
        secret,
        f"--project={project}",
        "--data-file=-",
    ]
    subprocess.run(cmd, input=json.dumps(payload, indent=2), text=True, check=True)


def capture_code_via_localhost(redirect_uri: str, expected_state: str) -> str:
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or 8080
    result = {}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "error" in qs:
                result["error"] = qs.get("error_description", qs["error"])[0]
            elif qs.get("state", [""])[0] != expected_state:
                result["error"] = "CSRF state mismatch"
            elif "code" in qs:
                result["code"] = qs["code"][0]
            else:
                result["error"] = "Missing code parameter"

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if "code" in result:
                self.wfile.write(
                    b"<h2>LinkedIn authorization received!</h2>"
                    b"<p>You can close this tab and return to your terminal.</p>"
                )
            else:
                self.wfile.write(
                    f"<h2>Authorization failed</h2><p>{result.get('error')}</p>".encode("utf-8")
                )

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer((host, port), CallbackHandler)
    print(f"Listening for OAuth callback on http://{host}:{port}{parsed.path or '/'} ...")
    server.handle_request()
    server.server_close()

    if "error" in result:
        raise RuntimeError(f"LinkedIn OAuth failed: {result['error']}")
    return result["code"]


def exchange_code(client_id: str, client_secret: str, redirect_uri: str, code: str) -> dict:
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Token exchange failed ({e.code}): {detail}") from e


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-authorize LinkedIn OAuth token and save to GCP Secret Manager.")
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--secret", default=DEFAULT_SECRET)
    parser.add_argument("--scope", default=DEFAULT_SCOPE)
    parser.add_argument("--manual", action="store_true", help="Paste the redirect URL manually instead of starting a local server.")
    args = parser.parse_args()

    print(f"Reading {args.secret} from GCP project {args.project} ...")
    creds = read_secret(args.project, args.secret)
    client_id = creds["client_id"]
    client_secret = creds["client_secret"]
    redirect_uri = creds.get("redirect_uri") or "http://localhost:8080/callback"

    state = secrets.token_urlsafe(16)
    auth_url = f"{AUTH_URL}?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": args.scope,
        }
    )

    print("\nOpen this URL in your browser (opening automatically):\n")
    print(auth_url)
    print()
    webbrowser.open(auth_url)

    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    use_localhost = (not args.manual) and parsed_redirect.hostname in ("localhost", "127.0.0.1")

    if use_localhost:
        code = capture_code_via_localhost(redirect_uri, state)
    else:
        pasted = input("Paste the full redirect URL after approving in LinkedIn: ").strip()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)
        if qs.get("state", [""])[0] != state:
            raise RuntimeError("CSRF state mismatch")
        code = qs["code"][0]

    print("Exchanging authorization code for fresh tokens ...")
    tokens = exchange_code(client_id, client_secret, redirect_uri, code)

    creds["access_token"] = tokens["access_token"]
    if tokens.get("refresh_token"):
        creds["refresh_token"] = tokens["refresh_token"]
        print("Received new access_token AND refresh_token.")
    else:
        print("Received new access_token (no refresh_token returned — valid for 60 days).")

    print(f"Saving new version to GCP Secret {args.secret} ...")
    write_secret(args.project, args.secret, creds)
    print("Done! LinkedIn credentials updated in GCP Secret Manager.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
