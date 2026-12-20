"""The local API must only obey its own page: no CSRF, no DNS rebinding, no path traversal."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from skillmgr.config import ConfigStore  # noqa: E402
from skillmgr.server import allowed_hosts, create_server, find_unsafe_name, is_safe_path_segment  # noqa: E402


class ServerSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ConfigStore(Path(self.tmp.name))
        self.server = create_server(self.store, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        hdrs.update(headers or {})
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def _dismiss(self, headers: dict[str, str], content_type: str = "application/json"):
        body = json.dumps({"id": "probe"}).encode()
        return self._request("POST", "/api/inbox/dismiss", body, {"Content-Type": content_type, **headers})

    def _dismissed(self) -> list[str]:
        return self.store.load().get("dismissed_inbox_ids", [])

    def test_same_origin_post_is_accepted(self) -> None:
        status, _ = self._dismiss({"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        self.assertIn("probe", self._dismissed())

    def test_localhost_alias_is_accepted(self) -> None:
        status, _ = self._dismiss({"Host": f"localhost:{self.port}", "Origin": f"http://localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_cross_origin_post_is_rejected(self) -> None:
        status, _ = self._dismiss({"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertNotIn("probe", self._dismissed())

    def test_sec_fetch_cross_site_is_rejected(self) -> None:
        status, _ = self._dismiss({"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_form_style_post_is_rejected(self) -> None:
        # A plain <form> or fetch(no-cors) can only send text/plain or form encodings without preflight.
        status, _ = self._dismiss({}, content_type="text/plain")
        self.assertEqual(status, 415)
        self.assertNotIn("probe", self._dismissed())

    def test_dns_rebinding_host_is_rejected(self) -> None:
        status, _ = self._request("GET", "/api/backups", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 403)
        status, _ = self._dismiss({"Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 403)

    def test_static_page_still_served(self) -> None:
        status, data = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", data.lower())

    def test_traversal_names_are_rejected_before_any_action(self) -> None:
        for payload in (
            {"skill": "../../etc", "scope": "global"},
            {"skill": "ok", "scope": "../outside"},
            {"skill": "ok", "target_scope": "a/b"},
            {"items": [{"skill": "..", "workspace": "global", "tool": "codebuddy"}]},
            {"skills": ["fine", "..\\up"]},
        ):
            status, data = self._request(
                "POST", "/api/hub/delete-skill", json.dumps(payload).encode(), {"Content-Type": "application/json"}
            )
            self.assertEqual(status, 400, payload)
            self.assertIn(b"invalid name", data)
        status, _ = self._request("GET", "/api/view?skill=../x")
        self.assertEqual(status, 400)

    def test_name_helpers(self) -> None:
        for ok in ("api-create", "My Backend 2", "技能-中文", "v1.2"):
            self.assertTrue(is_safe_path_segment(ok), ok)
        for bad in ("..", ".", "a/b", "a\\b", "x\x00y"):
            self.assertFalse(is_safe_path_segment(bad), bad)
        self.assertIsNone(find_unsafe_name({"skill": "a", "scope": "global", "items": [{"skill": "b"}]}))
        self.assertIn("127.0.0.1:8666", allowed_hosts("127.0.0.1", 8666))
        self.assertIn("localhost:8666", allowed_hosts("0.0.0.0", 8666))
        self.assertIn("192.168.1.5:8666", allowed_hosts("192.168.1.5", 8666))


if __name__ == "__main__":
    unittest.main()
