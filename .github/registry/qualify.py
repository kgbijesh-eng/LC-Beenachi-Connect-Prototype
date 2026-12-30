"""Prove exactly two existing GHCR package grants with an inert OCI artifact.

This job never consumes a real release, member file, build context or deployment key.
It publishes only this fixed non-serving qualification artifact. It cannot promote images.
"""
import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


REPO = "kgbijesh-eng/LC-Beenachi-Connect-Prototype"
OWNER = REPO.split("/")[0]
PACKAGES = ["lcb-rc-private-web","lcb-rc-private-api"]
TAG = "access-proof-v1-static"
MEDIA = "application/vnd.oci.image.manifest.v1+json"
KIND = "application/vnd.club.access-check.v1+json"
API = "https://api.github.com"
REGISTRY = "https://ghcr.io"
BRANCH = "refs/heads/main"
CHECK_BRANCH = "refs/heads/codex/club-registry-authorization-v1"
WORKFLOW = ".github/workflows/registry-qualification.yml"


class Gate(Exception):
    pass


def require(ok, diagnostic):
    if not ok:
        raise Gate(diagnostic)


class DenyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *unused):
        return None


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), DenyRedirect())


def call(method, url, headers, payload=None, accepted=(200,)):
    # Neither the provider response body nor the upload session location is logged.
    request = urllib.request.Request(url, method=method, headers=headers, data=payload)
    try:
        response = HTTP.open(request, timeout=22)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        require(response.code in accepted, "HTTP " + str(response.code))
        raw = response.read(262145)
        require(len(raw) <= 262144, "oversized response")
        return response.code, response.headers, raw


def github_visibility(name, job):
    require(name in PACKAGES, "unexpected package")
    endpoint = API + "/users/" + OWNER + "/packages/container/" + name
    _, _, content = call("GET", endpoint, {
        "Authorization": "Bearer " + job,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    item = json.loads(content)
    require(item.get("visibility") == "private" and item.get("name") == name
            and item.get("package_type") == "container"
            and item.get("owner", {}).get("login") == OWNER
            and type(item.get("id")) is int and item["id"] > 0, "wrong package or visibility")
    return item["id"]


def authenticate(name, job):
    scope = "repository:" + OWNER + "/" + name + ":pull,push"
    request = urllib.parse.urlencode({"service": "ghcr.io", "scope": scope})
    auth = base64.b64encode((OWNER + ":" + job).encode()).decode("ascii")
    _, _, data = call("GET", REGISTRY + "/token?" + request, {"Authorization": "Basic " + auth})
    value = json.loads(data).get("token")
    require(isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]{12,8192}", value), "missing scoped identity")
    return {"Authorization": "Bearer " + value}


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def fixture():
    payload = canonical({"kind": "publication qualification", "schema": 1, "serving": False})
    blobs = {digest(b"{}"): b"{}", digest(payload): payload}

    def descriptor(kind, raw):
        return {"digest": digest(raw), "mediaType": kind, "size": len(raw)}

    manifest = canonical({
        "schemaVersion": 2, "mediaType": MEDIA, "artifactType": KIND,
        "config": descriptor("application/vnd.oci.empty.v1+json", b"{}"),
        "layers": [descriptor(KIND, payload)],
        "annotations": {"org.opencontainers.image.description": "Synthetic access verification only"},
    })
    return blobs, manifest


def missing(raw, code):
    errors = json.loads(raw).get("errors")
    return isinstance(errors, list) and len(errors) == 1 and errors[0].get("code") == code


def manifest_at(base, reference, session, proof, allow_absent=False):
    status, headers, raw = call("GET", base + "/manifests/" + reference,
                                 {**session, "Accept": MEDIA}, accepted=(200, 404) if allow_absent else (200,))
    if status == 404:
        require(missing(raw, "MANIFEST_UNKNOWN"), "tag absence unproven")
        return False
    require(headers.get("Docker-Content-Digest") == digest(proof) and raw == proof,
            "reserved tag or digest mismatch")
    return True


def upload_url(base, reply):
    location = reply.get("Location")
    require(location and not re.search(r"[\x00-\x20\\#]", location), "untrusted upload location")
    url = urllib.parse.urljoin(base + "/blobs/uploads/", location)
    parsed = urllib.parse.urlsplit(url)
    # GHCR can return /upload/<id> from the standard /uploads/ session endpoint.
    prefix = urllib.parse.urlsplit(base).path + "/blobs/"
    route = parsed.path[len(prefix):]
    require(parsed.scheme == "https" and parsed.netloc == "ghcr.io"
            and parsed.path.startswith(prefix)
            and re.fullmatch(r"uploads?/[A-Za-z0-9._~-]+", route)
            and route.split("/")[1] not in (".", "..")
            and "digest" not in urllib.parse.parse_qs(parsed.query, keep_blank_values=True), "unexpected upload route")
    return url


def verify_blob(base, sha, blob, session):
    status, meta, _ = call("HEAD", base + "/blobs/" + sha, session, accepted=(200, 404))
    if status == 404:
        _, post, _ = call("POST", base + "/blobs/uploads/", session, b"", (202,))
        upload = upload_url(base, post)
        binary = {**session, "Content-Type": "application/octet-stream"}
        _, patch, _ = call("PATCH", upload, {**binary, "Content-Range": "0-" + str(len(blob) - 1)}, blob, (202,))
        target = upload_url(base, patch)
        sep = "&" if "?" in target else "?"
        _, result, _ = call("PUT", target + sep + "digest=" + sha, binary, b"", (201,))
        require(result.get("Docker-Content-Digest") == sha, "upload digest mismatch")
        _, meta, _ = call("HEAD", base + "/blobs/" + sha, session)
    require(meta.get("Docker-Content-Digest") == sha and int(meta.get("Content-Length", "-1")) == len(blob),
            "blob readback mismatch")


def qualify(job, checkpoint):
    blobs, proof = fixture()
    checkpoint("privacy preflight")
    identities = [github_visibility(name, job) for name in PACKAGES]
    require(len(set(identities)) == 2, "package identity collision")
    checkpoint("registry authorization")
    pairs = []
    for name in PACKAGES:
        base = REGISTRY + "/v2/" + OWNER + "/" + name
        session = authenticate(name, job)
        exists = manifest_at(base, TAG, session, proof, True)
        pairs.append((base, session, exists))
    for number, (base, session, exists) in enumerate(pairs, 1):
        checkpoint("synthetic publication " + str(number))
        for sha, blob in blobs.items():
            verify_blob(base, sha, blob, session)
        # A second run proves writer access against the same digest, without moving a release tag.
        reference = digest(proof) if exists else TAG
        _, meta, _ = call("PUT", base + "/manifests/" + reference,
                          {**session, "Content-Type": MEDIA}, proof, (201,))
        require(meta.get("Docker-Content-Digest") == digest(proof), "manifest write mismatch")
        manifest_at(base, TAG, session, proof)
        manifest_at(base, digest(proof), session, proof)
        print("PASS private qualification package", number, "manifest write and immutable readback", flush=True)
    checkpoint("final visibility")
    require([github_visibility(name, job) for name in PACKAGES] == identities, "package changed")
    return digest(proof)


def trusted(context):
    branch = context.get("GITHUB_REF")
    event = context.get("GITHUB_EVENT_NAME")
    return (context.get("GITHUB_REPOSITORY") == REPO
            and context.get("GITHUB_ACTOR") == context.get("GITHUB_TRIGGERING_ACTOR") == OWNER
            and context.get("GITHUB_WORKFLOW_REF") == REPO + "/" + WORKFLOW + "@" + str(branch)
            and ((event == "workflow_dispatch" and branch == BRANCH)
                 or (event == "push" and branch == CHECK_BRANCH and context.get("GITHUB_RUN_ATTEMPT") == "1"))
            and not any(context.get(name, "").lower() in ("1", "true") for name in ("ACTIONS_STEP_DEBUG", "ACTIONS_RUNNER_DEBUG")))


def main():
    stage = "job boundary"
    def checkpoint(message):
        nonlocal stage
        stage = message

    try:
        require(trusted(os.environ), "untrusted job")
        token = os.environ.pop("GH_JOB_IDENTITY", None)
        require(token, "built-in job identity unavailable")
        result = qualify(token, checkpoint)
        print("PASS private synthetic pair. No deployment or application release. Test digest:", result)
        return 0
    except Gate as refusal:
        print("FAIL:", stage, str(refusal))
    except Exception:
        print("FAIL:", stage, "verification incomplete")
    return 1


if __name__ == "__main__":
    sys.exit(main())
