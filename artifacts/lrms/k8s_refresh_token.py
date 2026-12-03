#!/usr/bin/env python3
#
# CLUES - Cluster Energy Saving System
# Copyright (C) 2015 - GRyCAP - Universitat Politecnica de Valencia
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Bootstrap auth.dat and refresh its access token using a supplied refresh token.

Configuration is supplied through environment variables so credentials never
need to appear in process arguments:
  AUTH_FILE, REFRESH_TOKEN_FILE, REFRESH_TOKEN, AUTH_BOOTSTRAP_URL,
  AUTH_BOOTSTRAP_TOKEN, CLIENT_ID, CLIENT_SECRET, POD_NAMESPACE,
  RESTART_DEPLOYMENT.
"""

import base64
import hashlib
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_AUTH_FILE = "/usr/local/ec3/auth.dat"
DEFAULT_REFRESH_TOKEN_FILE = "/usr/local/ec3/refresh.dat"
REFRESH_BEFORE_SECONDS = 600


def log(message):
    print(message, flush=True)


def atomic_write(path, data):
    """Write bytes safely on the shared volume with owner-only permissions."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".token-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def sha256_file(path):
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for block in iter(lambda: source.read(65536), b""):
                digest.update(block)
        return digest.hexdigest()
    except FileNotFoundError:
        return None


def http_json(url, data=None, headers=None, timeout=30):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, context=ssl.create_default_context(), timeout=timeout) as response:
            body = response.read()
            if response.status < 200 or response.status >= 300:
                raise RuntimeError("HTTP request failed with status {}".format(response.status))
    except urllib.error.HTTPError as error:
        # Show the provider's diagnostic while redacting credentials/tokens in case
        # the endpoint echoes submitted values in its error response.
        raw_body = error.read(8192).decode("utf-8", errors="replace").strip()
        secrets = [
            os.environ.get("CLIENT_SECRET", ""),
            os.environ.get("AUTH_BOOTSTRAP_TOKEN", ""),
            os.environ.get("REFRESH_TOKEN", ""),
        ]
        for token_env in ("AUTH_FILE", "REFRESH_TOKEN_FILE"):
            token_path = os.environ.get(token_env, "")
            if token_path:
                try:
                    with open(token_path, "r", encoding="utf-8") as source:
                        contents = source.read()
                    secrets.append(contents)
                    if token_env == "REFRESH_TOKEN_FILE":
                        secrets.append(contents.strip())
                except OSError:
                    pass
        safe_body = raw_body
        for secret in sorted((value for value in secrets if value), key=len, reverse=True):
            safe_body = safe_body.replace(secret, "[REDACTED]")
        try:
            parsed = json.loads(safe_body)
            if isinstance(parsed, dict):
                details = "; ".join(
                    "{}={}".format(key, value)
                    for key, value in parsed.items()
                    if key in ("error", "error_description", "message", "detail")
                    and isinstance(value, (str, int, float))
                )
                safe_body = details or safe_body
        except json.JSONDecodeError:
            pass
        diagnostic = safe_body[:2000] if safe_body else "<empty response body>"
        raise RuntimeError(
            "HTTP request failed with status {}: {}".format(error.code, diagnostic)
        ) from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError("HTTP request failed ({})".format(type(error).__name__)) from None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("HTTP endpoint returned invalid JSON") from None


def download_auth_file(path):
    url = os.environ.get("AUTH_BOOTSTRAP_URL", "").strip()
    token = os.environ.get("AUTH_BOOTSTRAP_TOKEN", "").strip()
    if not url or not token:
        raise RuntimeError("auth.dat is missing and bootstrap URL/token are not configured")
    if not url.lower().startswith("https://"):
        raise RuntimeError("auth bootstrap URL must use HTTPS")
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(request, context=ssl.create_default_context(), timeout=60) as response:
            content = response.read()
            if response.status != 200 or not content:
                raise RuntimeError("IM auth-file download returned an empty or unsuccessful response")
    except urllib.error.HTTPError as error:
        raise RuntimeError("IM auth-file download failed with HTTP {}".format(error.code)) from None
    except urllib.error.URLError as error:
        raise RuntimeError("IM auth-file download failed ({})".format(type(error).__name__)) from None
    atomic_write(path, content)
    log("Downloaded auth.dat to the persistent volume")


def decode_jwt_claims(token):
    parts = token.split(".")
    if len(parts) < 2:
        raise RuntimeError("access token is not a decodable JWT")
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("access token JWT payload is invalid") from None


def check_refresh_token_expiry(token, now=None):
    """Check a JWT refresh token's exp locally, without contacting the issuer."""
    parts = token.split(".")
    if len(parts) < 2:
        log("WARNING: refresh token is opaque; its expiration cannot be checked locally, proceeding with normal refresh")
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        log("WARNING: refresh token JWT payload cannot be decoded; expiration cannot be checked locally, proceeding with normal refresh")
        return None
    expiry = claims.get("exp")
    if not isinstance(expiry, (int, float)):
        log("WARNING: refresh token has no numeric exp claim; expiration cannot be checked locally, proceeding with normal refresh")
        return None
    current_time = time.time() if now is None else now
    if expiry <= current_time:
        raise RuntimeError("refresh token has expired (exp={} Unix); no refresh request was made".format(int(expiry)))
    remaining = int(expiry - current_time)
    log("Refresh token has not expired; {} seconds remain".format(remaining))
    return expiry


def auth_line_fields(line):
    return [part.strip() for part in line.split(";")]


def read_access_token(auth_path):
    with open(auth_path, "r", encoding="utf-8") as source:
        lines = source.read().splitlines()
    # Prefer the IM bearer token. Also support the EC3 OIDC credential entry,
    # where the access token is stored in its password field.
    candidates = []
    for line in lines:
        lowered = line.lower()
        fields = auth_line_fields(line)
        if "infrastructuremanager" in lowered:
            candidates.extend((field.split("=", 1)[1].strip().strip("'\"")
                               for field in fields
                               if field.lower().startswith("token =") and "=" in field))
        if "3.x_oidc_access_token" in lowered:
            candidates.extend((field.split("=", 1)[1].strip().strip("'\"")
                               for field in fields
                               if field.lower().startswith("password =") and "=" in field))
    for candidate in candidates:
        if candidate:
            return candidate
    raise RuntimeError("could not find an access token in auth.dat")


def replace_field(line, field_name, value):
    pattern = re.compile(r"(\b" + re.escape(field_name) + r"\s*=\s*)(?:'[^']*'|\"[^\"]*\"|[^;]+)")
    replacement, count = pattern.subn(lambda match: match.group(1) + "'" + value + "'", line, count=1)
    if count:
        return replacement
    return line


def save_access_token(auth_path, access_token):
    with open(auth_path, "r", encoding="utf-8") as source:
        lines = source.read().splitlines()
    updated = []
    found = False
    for line in lines:
        lowered = line.lower()
        if "3.x_oidc_access_token" in lowered and re.search(r"\bpassword\s*=", line):
            line = replace_field(line, "password", access_token)
            found = True
        if "infrastructuremanager" in lowered and re.search(r"\btoken\s*=", line):
            line = replace_field(line, "token", access_token)
            found = True
        updated.append(line)
    if not found:
        raise RuntimeError("auth.dat has no supported access-token field to update")
    atomic_write(auth_path, ("\n".join(updated) + "\n").encode("utf-8"))


def get_token_endpoint(access_token):
    claims = decode_jwt_claims(access_token)
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer.startswith("https://"):
        raise RuntimeError("access token has no valid HTTPS issuer")
    configuration = http_json(issuer.rstrip("/") + "/.well-known/openid-configuration")
    endpoint = configuration.get("token_endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        raise RuntimeError("OpenID configuration has no valid HTTPS token endpoint")
    return endpoint


def request_token(endpoint, form):
    body = urllib.parse.urlencode(form).encode("utf-8")
    return http_json(endpoint, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})


def get_or_refresh_tokens(auth_path, refresh_path):
    # The access token may already be expired. Decode its issuer only to discover
    # the OAuth endpoint; validity is determined by the authorization server when
    # it validates the refresh token grant below.
    access_token = read_access_token(auth_path)
    decode_jwt_claims(access_token)

    configured_refresh_token = os.environ.get("REFRESH_TOKEN", "").strip()
    try:
        with open(refresh_path, "r", encoding="utf-8") as source:
            refresh_token = source.read().strip()
    except FileNotFoundError:
        refresh_token = ""

    # Replace a persisted token only when explicitly requested. This allows an
    # operator-supplied token to update the PVC without overwriting a rotated
    # refresh token on every scheduled run.
    replace_refresh_token = os.environ.get("REPLACE_REFRESH_TOKEN", "").lower() in ("1", "true", "yes")
    if configured_refresh_token and (not refresh_token or replace_refresh_token):
        refresh_token = configured_refresh_token
        atomic_write(refresh_path, refresh_token.encode("utf-8"))
        log("Initialized refresh.dat from the configured refresh_token input")
    if not refresh_token:
        raise RuntimeError("refresh.dat is missing and no refresh_token input was provided")
    check_refresh_token_expiry(refresh_token)

    client_id = os.environ.get("CLIENT_ID", "")
    client_secret = os.environ.get("CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise RuntimeError("OAuth client credentials are required to refresh the access token")

    endpoint = get_token_endpoint(access_token)
    log("Refresh token is unexpired; requesting access-token renewal")
    result = request_token(endpoint, {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })
    new_access_token = result.get("access_token")
    if not new_access_token:
        raise RuntimeError("OAuth refresh response is missing the access token")
    rotated_refresh_token = result.get("refresh_token")
    if rotated_refresh_token:
        atomic_write(refresh_path, rotated_refresh_token.encode("utf-8"))
    save_access_token(auth_path, new_access_token)
    log("Refresh token accepted; access token refreshed and auth.dat updated")
    return True


def restart_adapter_if_configured():
    deployment = os.environ.get("RESTART_DEPLOYMENT", "").strip()
    namespace = os.environ.get("POD_NAMESPACE", "kube-system").strip()
    if not deployment:
        return
    token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    ca_path = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    try:
        with open(token_path, "r", encoding="utf-8") as source:
            bearer = source.read().strip()
        context = ssl.create_default_context(cafile=ca_path)
        url = "https://kubernetes.default.svc/apis/apps/v1/namespaces/{}/deployments/{}".format(
            urllib.parse.quote(namespace, safe=""), urllib.parse.quote(deployment, safe=""))
        patch = {"spec": {"template": {"metadata": {"annotations": {
            "im-autoscaler.grycap.eu/auth-updated-at": str(int(time.time()))
        }}}}}
        request = urllib.request.Request(
            url,
            data=json.dumps(patch).encode("utf-8"),
            method="PATCH",
            headers={
                "Authorization": "Bearer " + bearer,
                "Content-Type": "application/strategic-merge-patch+json",
            },
        )
        with urllib.request.urlopen(request, context=context, timeout=15) as response:
            response.read()
        log("Restarted deployment {} after auth.dat changed".format(deployment))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            log("Adapter Deployment is not present yet; skipping restart")
            return
        raise RuntimeError("Kubernetes Deployment restart failed with HTTP {}".format(error.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RuntimeError("Kubernetes Deployment restart failed ({})".format(type(error).__name__)) from None


def main():
    auth_path = os.environ.get("AUTH_FILE", DEFAULT_AUTH_FILE)
    refresh_path = os.environ.get("REFRESH_TOKEN_FILE", DEFAULT_REFRESH_TOKEN_FILE)
    before = sha256_file(auth_path)
    if not before:
        download_auth_file(auth_path)

    get_or_refresh_tokens(auth_path, refresh_path)
    after = sha256_file(auth_path)
    if before != after:
        restart_adapter_if_configured()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - command-line tool reports concise safe errors
        log("Token bootstrap/refresh failed: {}".format(error))
        sys.exit(1)
