#!/usr/bin/env python3
"""
harbor_sif_download.py — Download SIF images from a Harbor registry with automatic resume support.
 
Usage:
    python3 harbor_sif_download.py rinchen.cnb.csic.es/scipion/apptainer-spa:latest
    python3 harbor_sif_download.py rinchen.cnb.csic.es/scipion/apptainer-spa:latest -o my_image.sif
    python3 harbor_sif_download.py rinchen.cnb.csic.es/scipion/apptainer-spa:latest --user myuser --password mypass
"""
 
import sys
import os
import json
import argparse
import time
import hashlib
import ssl
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

 
# ── Terminal colors ───────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
GREY   = "\033[90m"
 
 
def log(msg, color=RESET):
    print(f"{color}{msg}{RESET}", flush=True)
 
 
def parse_image_ref(ref):
    """
    Parses an image reference of the form:
      host/project/image:tag
      host:port/project/image:tag
    Returns (host, repo, tag).
    """
    # Split off tag
    if ":" in ref.split("/")[-1]:
        ref_no_tag, tag = ref.rsplit(":", 1)
    else:
        ref_no_tag, tag = ref, "latest"
 
    # Split host from the rest
    parts = ref_no_tag.split("/", 1)
    if len(parts) != 2:
        raise ValueError(f"Invalid reference: '{ref}'. Expected format: host/project/image:tag")
 
    host, repo = parts
    return host, repo, tag
 
 
def get_token(host, repo, user=None, password=None, ssl_context=None):
    """Obtains an anonymous or authenticated Bearer token from Harbor."""
    token_url = (
        f"https://{host}/service/token"
        f"?service=harbor-registry"
        f"&scope=repository:{repo}:pull"
    )
    req = urllib.request.Request(token_url)
 
    if user and password:
        import base64
        creds = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {creds}")
 
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_context) as resp:
            data = json.loads(resp.read())
            token = data.get("token") or data.get("access_token")
            if not token:
                raise RuntimeError("Server response does not contain a token.")
            return token
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Error fetching token ({e.code}): {e.reason}")
 
 
def get_manifest(host, repo, tag, token, ssl_context=None):
    """Fetches the OCI manifest for the image."""
    url = f"https://{host}/v2/{repo}/manifests/{tag}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.oci.image.manifest.v1+json")
 
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_context) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"Error fetching manifest ({e.code}): {body}")
 
 
def find_sif_layer(manifest):
    """Extracts the SIF layer from the manifest. Raises an error if the image is not a SIF."""
    layers = manifest.get("layers", [])
    for layer in layers:
        if "sif" in layer.get("mediaType", "").lower():
            return layer
    raise RuntimeError(
        "The image contains no SIF layers. "
        "It may be a standard OCI/Docker image; use 'apptainer pull' instead."
    )
 
 
def format_size(n_bytes):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n_bytes < 1024:
            return f"{n_bytes:.1f} {unit}"
        n_bytes /= 1024
    return f"{n_bytes:.1f} PB"
 
 
def format_speed(bps):
    return format_size(bps) + "/s"
 
 
def format_eta(seconds):
    if seconds < 0 or seconds > 86400 * 7:
        return "--:--:--"
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"
 
 
def verify_sha256(filepath, expected_digest):
    """Verifies the SHA-256 checksum of the downloaded file."""
    expected = expected_digest.replace("sha256:", "")
    sha256 = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(1024 * 1024):
            sha256.update(chunk)
    return sha256.hexdigest() == expected
 
 
def download_blob(
    host, repo, digest, output_path, token, total_size, ssl_context=None,
    chunk_size=64 * 1024 * 1024, workers=8,
):
    """Download a blob concurrently in resumable HTTP ranges."""
    url = f"https://{host}/v2/{repo}/blobs/{digest}"
    state_path = output_path + ".ranges.json"
    existing = os.path.getsize(output_path) if os.path.exists(output_path) else 0
    if existing >= total_size:
        log("  File already complete.", GREEN)
        return True

    try:
        state = None
        if os.path.exists(state_path):
            try:
                with open(state_path, encoding="utf-8") as state_file:
                    candidate = json.load(state_file)
                if candidate.get("total") == total_size and candidate.get("chunk") == chunk_size:
                    state = candidate
            except (OSError, ValueError):
                pass
        if state is None:
            # Preserve the old sequential downloader's contiguous partial file.
            start_at = existing
            chunks = [[start, min(start + chunk_size, total_size) - 1]
                      for start in range(start_at, total_size, chunk_size)]
            state = {"total": total_size, "chunk": chunk_size, "start": start_at, "done": []}
            with open(state_path + ".tmp", "w", encoding="utf-8") as state_file:
                json.dump(state, state_file)
            os.replace(state_path + ".tmp", state_path)
        else:
            chunks = [[start, min(start + chunk_size, total_size) - 1]
                      for start in range(state["start"], total_size, chunk_size)]

        completed = set(state["done"])
        pending = [(i, bounds) for i, bounds in enumerate(chunks) if i not in completed]
        if not pending:
            return True
        if existing:
            log(f"  Resuming from {format_size(existing)} / {format_size(total_size)}", CYAN)
        else:
            log(f"  Parallel ranges: {len(pending)} workers={workers}, block={format_size(chunk_size)}", CYAN)

        with open(output_path, "r+b" if os.path.exists(output_path) else "w+b") as output:
            output.truncate(total_size)
            output.flush()
            lock = Lock()
            file_lock = Lock()

            def fetch_range(item):
                index, (start, end) = item
                req = urllib.request.Request(url)
                req.add_header("Authorization", f"Bearer {token}")
                req.add_header("Range", f"bytes={start}-{end}")
                with urllib.request.urlopen(req, timeout=120, context=ssl_context) as response:
                    if response.status != 206:
                        raise RuntimeError(f"Range request returned HTTP {response.status}")
                    content_range = response.headers.get("Content-Range", "")
                    if content_range != f"bytes {start}-{end}/{total_size}":
                        raise RuntimeError(f"Unexpected Content-Range: {content_range}")
                    data = response.read(end - start + 1)
                    if len(data) != end - start + 1 or response.read(1):
                        raise RuntimeError(f"Incomplete range {start}-{end}")
                with file_lock:
                    output.seek(start)
                    output.write(data)
                    output.flush()
                with lock:
                    state["done"].append(index)
                    with open(state_path + ".tmp", "w", encoding="utf-8") as state_file:
                        json.dump(state, state_file)
                    os.replace(state_path + ".tmp", state_path)
                return len(data)

            transferred = 0
            started = time.time()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(fetch_range, item) for item in pending]
                for future in as_completed(futures):
                    transferred += future.result()
                    elapsed = max(time.time() - started, 0.001)
                    pct = (state["start"] + transferred) / total_size * 100
                    speed = transferred / elapsed
                    remaining = (total_size - state["start"] - transferred) / speed if speed else -1
                    print(
                        f"\r  {pct:5.1f}%  {format_size(state['start'] + transferred)}/"
                        f"{format_size(total_size)}  {format_speed(speed)}  ETA {format_eta(remaining)}   ",
                        end="", flush=True,
                    )
        print()
        if os.path.getsize(output_path) != total_size:
            raise RuntimeError("Downloaded file size does not match manifest")
        os.remove(state_path)
        return True
    except urllib.error.HTTPError as error:
        print()
        if error.code == 401:
            log("  Token expired, refreshing...", YELLOW)
            return False
        raise RuntimeError(f"HTTP error {error.code}: {error.reason}")
    except (urllib.error.URLError, TimeoutError, ConnectionResetError) as error:
        print()
        log(f"  Network error: {error}", YELLOW)
        return False
 
 
def main():
    parser = argparse.ArgumentParser(
        description="Download SIF images from a Harbor registry with automatic resume support."
    )
    parser.add_argument("image", help="Image reference: host/project/image:tag")
    parser.add_argument("-o", "--output", default=None, help="Output filename (.sif)")
    parser.add_argument("-u", "--user", default=None, help="Username (optional, for private registries)")
    parser.add_argument("-p", "--password", default=None, help="Password (optional)")
    parser.add_argument("--no-verify", action="store_true", help="Skip SHA-256 verification after download")
    parser.add_argument(
        "--no-ssl-verify",
        action="store_true",
        help="Skip SSL certificate verification (insecure)",
    )
    parser.add_argument("--retries", type=int, default=20, help="Maximum number of retries (default: 20)")
    parser.add_argument("--wait", type=int, default=10, help="Seconds between retries (default: 10)")
    args = parser.parse_args()
    ssl_context = ssl._create_unverified_context() if args.no_ssl_verify else None
 
    # ── Parse image reference ─────────────────────────────────────────────────
    try:
        host, repo, tag = parse_image_ref(args.image)
    except ValueError as e:
        log(f"ERROR: {e}", RED)
        sys.exit(1)
 
    # ── Output filename ───────────────────────────────────────────────────────
    image_name = repo.split("/")[-1]
    output_path = args.output or f"{image_name}-{tag}.sif"
 
    log(f"\n{BOLD}Harbor SIF Downloader{RESET}")
    log(f"  Registry : {host}", GREY)
    log(f"  Image    : {repo}:{tag}", GREY)
    log(f"  Output   : {output_path}", GREY)
    log("")
 
    # ── Fetch manifest ────────────────────────────────────────────────────────
    log("Fetching manifest...", CYAN)
    try:
        token = get_token(host, repo, args.user, args.password, ssl_context)
        manifest = get_manifest(host, repo, tag, token, ssl_context)
        layer = find_sif_layer(manifest)
    except RuntimeError as e:
        log(f"ERROR: {e}", RED)
        sys.exit(1)
 
    digest = layer["digest"]
    total_size = layer["size"]
    log(f"  Digest   : {digest[:19]}...{digest[-8:]}", GREY)
    log(f"  Size     : {format_size(total_size)}", GREY)
    log("")
 
    # ── Download loop with retries ────────────────────────────────────────────
    log("Starting download...", CYAN)
    for attempt in range(1, args.retries + 1):
        try:
            token = get_token(host, repo, args.user, args.password, ssl_context)
            success = download_blob(
                host, repo, digest, output_path, token, total_size, ssl_context
            )
        except RuntimeError as e:
            log(f"  ERROR: {e}", RED)
            success = False
 
        if success:
            break
 
        if attempt < args.retries:
            log(f"  Retry {attempt}/{args.retries} in {args.wait}s...", YELLOW)
            time.sleep(args.wait)
        else:
            log(f"\nERROR: Maximum retries ({args.retries}) reached.", RED)
            sys.exit(1)
 
    # ── SHA-256 verification ──────────────────────────────────────────────────
    if not args.no_verify:
        log("\nVerifying integrity (SHA-256)...", CYAN)
        if verify_sha256(output_path, digest):
            log("  ✓ Checksum verified successfully.", GREEN)
        else:
            log("  ✗ SHA-256 mismatch. The file may be corrupted.", RED)
            sys.exit(1)
 
    log(f"\n{BOLD}✓ Download complete: {output_path}{RESET}", GREEN)
 
 
if __name__ == "__main__":
    main()
 