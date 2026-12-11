"""Obtain a Google Sheets read-only OAuth grant on the operator's computer."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import shlex
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import certifi
import httpx

from crm_sheets import _OAUTH_URL, _READONLY_SCOPE


def authorize(client_file, output):
    client = json.loads(client_file.read_text(encoding="utf-8"))["installed"]
    client_id, client_secret = client["client_id"], client["client_secret"]
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    outcome = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            params = parse_qs(path.query)
            if path.path != "/oauth2/callback" or params.get("state") != [state]:
                self.send_error(404)
                return
            if len(params.get("code", [])) == 1 and not params.get("error"):
                outcome["code"] = params["code"][0]
            else:
                outcome["denied"] = True
            response = "You can close this tab and return to the local terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(response.encode())

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_port}/oauth2/callback"
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "scope": _READONLY_SCOPE, "access_type": "offline", "prompt": "consent",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        print("Откройте URL в браузере на этом компьютере и войдите выделенной учётной записью Google.")
        print(url, flush=True)
        deadline = time.monotonic() + 300
        while not outcome and time.monotonic() < deadline:
            server.handle_request()
    if "code" not in outcome:
        raise ValueError

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=certifi.where())
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, verify=tls) as http:
        response = http.post(_OAUTH_URL, data={
            "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect,
            "code": outcome["code"], "code_verifier": verifier, "grant_type": "authorization_code",
        })
        response.raise_for_status()
        token = response.json()
    if token.get("scope") != _READONLY_SCOPE or not token.get("refresh_token"):
        raise ValueError
    variables = {
        "YD_CRM_GOOGLE_CLIENT_ID": client_id,
        "YD_CRM_GOOGLE_CLIENT_SECRET": client_secret,
        "YD_CRM_GOOGLE_REFRESH_TOKEN": token["refresh_token"],
        "YD_CRM_REVIEW_KEY": secrets.token_hex(32),
    }
    with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        for name, value in variables.items():
            file.write(f"export {name}={shlex.quote(value)}\n")


def main():
    parser = argparse.ArgumentParser(description="Локальная авторизация Google Sheets только на чтение.")
    parser.add_argument("--client-json", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.expanduser().absolute()
    if output.exists():
        print("Выберите отдельный, ещё не созданный файл для авторизации.", file=sys.stderr)
        raise SystemExit(1)
    try:
        authorize(args.client_json.expanduser(), output)
    except Exception:
        print("Google Sheets OAuth не завершён. Проверьте согласие, приложение и право на запись закрытого файла.", file=sys.stderr)
        raise SystemExit(1) from None
    print("Учётные данные сохранены в закрытом файле. Используйте его только в локальном процессе CRM.")


if __name__ == "__main__":
    main()
