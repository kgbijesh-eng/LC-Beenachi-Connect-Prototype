"""Synthetic, offline OCI authorization and non-promotion regression tests."""
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qualify as q


class Store:
    def __init__(self):
        self.visibility = "private"
        self.registry = {}
        self.mutations = []
        self.wrong_tag = False
        self.fail_second = False
        self.rename = False
        self.corrupt = False
        self.scopes = {}
        self.readbacks = 0
        self.scope_call = 0

    def __call__(self, method, url, headers, payload=None, accepted=(200,)):
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        path = parsed.path
        if parsed.netloc == 'api.github.com':
            assert method == "GET" and headers["Authorization"] == "Bearer job"
            name = path.rsplit("/", 1)[-1]
            index = q.PACKAGES.index(name)
            self.readbacks += 1
            return 200, {}, q.canonical({"id": index + 1 + int(self.rename and self.readbacks > 2),
                                          "owner": {"login": q.OWNER}, "name": name,
                                          "visibility": self.visibility, "package_type": "container"})
        assert parsed.netloc == 'ghcr.io'
        if path == "/token":
            assert headers["Authorization"].startswith("Basic ")
            import urllib.parse as parse
            query = parse.parse_qs(parsed.query)
            assert query["service"] == ["ghcr.io"]
            scope = query["scope"][0]
            self.scope_call += 1
            if self.fail_second and self.scope_call == 2:
                raise q.Gate("HTTP 403")
            assert scope.endswith(':pull,push')
            self.scopes["Bearer " + "job-" + str(self.scope_call).zfill(15)] = scope.split(":")[1]
            return 200, {}, q.canonical({"token": "job-" + str(self.scope_call).zfill(15)})
        here = self.scopes[headers["Authorization"]]
        assert path.startswith("/v2/"+here+"/")
        category = path[len("/v2/"+here+"/"):]
        if method in ("PUT", "POST"):
            self.mutations.append((here, method, category))
        if category.startswith("manifests/"):
            loc = (here, category[10:])
            if method == "GET":
                if self.wrong_tag:
                    return 200, {"Docker-Content-Digest": q.digest(b"foreign")}, b"foreign"
                if loc not in self.registry:
                    return 404, {}, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}'
                body = self.registry[loc]
                if self.corrupt:
                    body += b" "
                return 200, {"Docker-Content-Digest": q.digest(body)}, body
            assert method == "PUT" and loc[1] in {q.TAG, q.digest(payload)}
            self.registry[loc] = payload
            self.registry[here, q.digest(payload)] = payload
            return 201, {"Docker-Content-Digest":q.digest(payload)}, b""
        if method == "HEAD":
            sha = category.split("/")[1]
            if (here, sha) not in self.registry:
                return 404, {}, b""
            return 200, {"Docker-Content-Digest":sha, "Content-Length":str(len(self.registry[here,sha]))}, b""
        if method == "POST":
            return 202, {"Location": path+"abc?state=x"}, b""
        if method == "PATCH":
            assert category == "blobs/uploads/abc" and "state=x" in parsed.query
            assert headers["Content-Range"] == "0-" + str(len(payload)-1)
            self.chunk = payload
            return 202, {"Location": path.replace("/uploads/","/upload/")+"?state=y"}, b""
        assert category == "blobs/upload/abc" and "state=y" in parsed.query
        assert method == "PUT" and payload == b"" and "digest="+q.digest(self.chunk) in parsed.query
        self.registry[here,q.digest(self.chunk)] = self.chunk
        return 201, {"Docker-Content-Digest":q.digest(self.chunk)}, b""


def dispatch(event="workflow_dispatch", ref=q.BRANCH):
    return {"GITHUB_REPOSITORY":q.REPO, "GITHUB_ACTOR":q.OWNER, "GITHUB_TRIGGERING_ACTOR":q.OWNER,
            "GITHUB_EVENT_NAME":event, "GITHUB_REF":ref, "GITHUB_RUN_ATTEMPT":"1",
            "GITHUB_WORKFLOW_REF":q.REPO+"/"+q.WORKFLOW+"@"+ref}


class Controls(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        fixture = patch.object(q, "call", self.store)
        fixture.start()
        self.addCleanup(fixture.stop)

    def qualify(self):
        with patch("builtins.print"):
            return q.qualify("job", lambda _: None)

    def test_two_verified_writes_and_no_tag_drift(self):
        first = self.qualify()
        self.assertEqual(first, self.qualify())
        changes = [(name, route[10:]) for name, verb, route in self.store.mutations if route.startswith('manifests/')]
        self.assertEqual(len(changes), 4)
        self.assertEqual([ref for _,ref in changes], [q.TAG]*2 + [first]*2)
        self.assertEqual({name for name,_ in changes}, {q.OWNER+"/"+name for name in q.PACKAGES})
        self.assertEqual(self.store.readbacks, 8)

    def test_visibility_and_denied_second_permission_hold_both(self):
        self.store.visibility = 'public'
        with self.assertRaises(q.Gate):
            self.qualify()
        self.store.visibility = 'private'
        self.store.fail_second = True
        with self.assertRaises(q.Gate):
            self.qualify()
        self.assertEqual(self.store.mutations, [])

    def test_conflicting_marker_no_mutation(self):
        self.store.wrong_tag = True
        with self.assertRaises(q.Gate):
            self.qualify()
        self.assertFalse(self.store.mutations)

    def test_readback_and_identity_are_required(self):
        for behavior in ('corrupt','rename'):
            self.store.readbacks = 0
            with patch.object(self.store, behavior, True):
                with self.assertRaises(q.Gate):
                    self.qualify()

    def test_no_cross_repository_or_redirect_transfer(self):
        base=q.REGISTRY+"/v2/c/first"
        for loc in ("https://invalid.test/v2/c/first/blobs/uploads/x", "//ghcr.io/other", "http://ghcr.io/other",
                    "https://ghcr.io/v2/c/first/blobs/uploads/../x", "https://ghcr.io/v2/c/second/blobs/uploads/x",
                    "/v2/c/first/blobs/uploads/a?digest=replaced", "/v2/c/first/blobs/uploads/%2e", ""):
            with self.assertRaises(q.Gate):
                q.upload_url(base, {"Location":loc})
        self.assertIsNone(q.DenyRedirect().redirect_request(None))

    def test_trusted_runner_only(self):
        self.assertTrue(q.trusted(dispatch()))
        self.assertTrue(q.trusted(dispatch('push',q.CHECK_BRANCH)))
        for context in (dispatch('push'),dispatch('pull_request_target'),dispatch('pull_request'),
                        dispatch('workflow_dispatch',q.CHECK_BRANCH),dispatch('workflow_run'),
                        dispatch('schedule'),dispatch('merge_group'),
                        {**dispatch(), 'GITHUB_REPOSITORY':'fork/fork'},
                        {**dispatch(), 'GITHUB_TRIGGERING_ACTOR':'other'},
                        {**dispatch(), 'ACTIONS_RUNNER_DEBUG':'true'},
                        {**dispatch(), 'GITHUB_WORKFLOW_REF':'other'},
                        {**dispatch('push',q.CHECK_BRANCH),'GITHUB_RUN_ATTEMPT':'2'}):
            self.assertFalse(q.trusted(context))

    def test_only_an_empty_config_and_synthetic_content(self):
        blobs,raw=q.fixture()
        obj=json.loads(raw)
        self.assertEqual(len(blobs),2)
        self.assertEqual(obj['artifactType'],q.KIND)
        self.assertEqual(blobs[obj['config']['digest']],b"{}")
        self.assertEqual(len(obj['layers']),1)
        self.assertEqual(json.loads(blobs[obj['layers'][0]['digest']]),
                         {"serving":False,"schema":1,"kind":"publication qualification"})
        self.assertNotIn('subject',obj)
        self.assertNotIn('org.opencontainers.image.source',obj['annotations'])
        self.assertNotIn(q.OWNER.encode(),raw)

    def test_controller_bytes_are_pinned(self):
        controller=Path(__file__).with_name("qualify.py").read_bytes().replace(b"\r\n",b"\n")
        definition=Path(__file__).resolve().parents[2].joinpath(q.WORKFLOW).read_text()
        self.assertIn(hashlib.sha256(controller).hexdigest(),definition)
        self.assertEqual(definition.count("packages: write"),1)
        self.assertNotIn('uses:',definition)
        for forbidden in ('ACTIONS_RUNTIME_TOKEN','secrets.', 'pull_request','workflow_call',
                          'self-hosted','push: main','packages: admin','contents: write'):
            self.assertNotIn(forbidden,definition)


if __name__ == "__main__":
    unittest.main()
