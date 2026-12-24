#!/usr/bin/env python3
"""Submit one locally held assistance.json to an owned Hive instance as a CMS envelope."""
import argparse
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import ssl
import subprocess
from tempfile import TemporaryDirectory
from urllib import parse, request


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Hive redirects are not accepted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hive-url", required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--recipient-sha256", help="optional independently verified recipient fingerprint")
    args = parser.parse_args()
    url = parse.urlsplit(args.hive_url)
    if url.scheme not in ("https", "http") or not url.hostname or url.username or url.password or url.query or url.fragment:
        parser.error("Expected an HTTP(S) Hive origin")
    if url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1", "localhost"):
        parser.error("Use trusted HTTPS or localhost through an authenticated SSH tunnel for Hive credentials")
    if not args.instance or "/" in args.instance or args.instance in (".", ".."):
        parser.error("Invalid instance ID")
    raw = args.input.read_bytes()
    if not isinstance(json.loads(raw), dict):
        parser.error("Expected a Decomposer assistance JSON object")
    sha = hashlib.sha256(raw).hexdigest()
    endpoint = args.hive_url.rstrip("/") + "/api/instances/" + parse.quote(args.instance, safe="") + "/student-inputs/"
    token = os.environ.get("HIVE_API_TOKEN") or getpass.getpass("Hive access token: ")
    headers = {"Authorization": "Bearer " + token}
    client = request.build_opener(NoRedirect())
    with client.open(request.Request(endpoint + "recipient", headers=headers), timeout=30) as response:
        pem = json.load(response)["certificate"]
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if args.recipient_sha256 and not hmac.compare_digest(fingerprint, args.recipient_sha256.lower().replace(":", "")):
        raise SystemExit("Hive recipient fingerprint does not match")
    with TemporaryDirectory() as tmp:
        cert = Path(tmp) / "recipient.pem"
        cert.write_text(pem, encoding="ascii")
        result = subprocess.run(["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                                 "-recip", str(cert)], input=raw, capture_output=True, check=True, timeout=30)
    headers["Content-Type"] = "application/pkcs7-mime"
    req = request.Request(endpoint + sha, headers=headers, method="PUT", data=result.stdout)
    with client.open(req, timeout=60) as response:
        receipt = json.load(response)
    if receipt.get("sha256") != sha or receipt.get("ready") is not True:
        raise SystemExit("Invalid Hive delivery receipt")
    print(json.dumps({"instance": args.instance, "sha256": sha, "ready": True}))


if __name__ == "__main__":
    main()
