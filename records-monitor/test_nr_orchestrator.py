"""Tests for nr-orchestrator.py download and seen-docs handling.

Run with:  python3 -m unittest records-monitor/test_nr_orchestrator.py
       or: cd records-monitor && python3 -m unittest test_nr_orchestrator

Stdlib only. Every HTTP call goes to a fake urlopen; any real socket
connection makes the test fail.
"""
import importlib.util
import io
import json
import os
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "nr-orchestrator.py"


def load_orchestrator():
    spec = importlib.util.spec_from_file_location("nr_orchestrator", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeResponse(io.BytesIO):
    def __init__(self, body=b"", headers=None, fail_after=None):
        super().__init__(body)
        self.headers = headers if headers is not None else {"Content-Length": str(len(body))}
        self._fail_after = fail_after

    def read(self, size=-1):
        if self._fail_after is not None:
            if self.tell() >= self._fail_after:
                raise TimeoutError("timed out mid-download")
            if size is None or size < 0 or self.tell() + size > self._fail_after:
                size = self._fail_after - self.tell()
        return super().read(size)


class FakeNextRequest:
    """Stands in for urllib.request.urlopen.

    docs:       {prr_id: [doc dicts]} returned by the documents listing.
    downloads:  {doc_id: bytes | Exception | callable returning FakeResponse}.
    """

    def __init__(self, docs, downloads):
        self.docs = docs
        self.downloads = downloads
        self.download_requests = []
        self.telegram = []

    def __call__(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        m = re.search(r"/request_documents/(\d+)/download$", url)
        if m:
            doc_id = int(m.group(1))
            self.download_requests.append(doc_id)
            spec = self.downloads[doc_id]
            if isinstance(spec, Exception):
                raise spec
            if callable(spec):
                return spec()
            return FakeResponse(spec)
        if "/client/request_documents?" in url:
            prr = re.search(r"request_id=([^&]+)", url).group(1)
            return FakeResponse(json.dumps(self.docs.get(prr, [])).encode())
        if "api.telegram.org" in url:
            self.telegram.append(json.loads(req.data.decode()))
            return FakeResponse(b'{"ok": true}')
        raise AssertionError(f"unexpected request in test: {url}")


def _no_network(*args, **kwargs):
    raise AssertionError("test tried to open a real network connection")


class OrchestratorTestBase(unittest.TestCase):
    PRR = "26-3095"

    def setUp(self):
        self.mod = load_orchestrator()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.dl_base = root / "downloads"
        cookie = root / "nr-cookies.txt"
        cookie.write_text(".nextrequest.com\tTRUE\t/\tTRUE\t0\t_nextrequest_session\tabc%3D\n")
        prr_list = root / "prr-list.json"
        prr_list.write_text(json.dumps({"prrs": [{"id": self.PRR, "dept": "Controller", "subject": "Audit records"}]}))
        self.seen_file = root / "seen-docs.json"
        self.seen_file.write_text("{}")
        self.summary_file = root / "nr-new-docs.json"

        for name, value in {
            "COOKIE_FILE": str(cookie),
            "PRR_LIST": str(prr_list),
            "SEEN_DOCS": str(self.seen_file),
            "DL_BASE": str(self.dl_base),
            "NR_NEW_DOCS": str(self.summary_file),
        }.items():
            p = mock.patch.object(self.mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        # Drive is out of scope here; no token means uploads are skipped.
        p = mock.patch.object(self.mod, "drive_token", return_value="")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(socket.socket, "connect", _no_network)
        p.start()
        self.addCleanup(p.stop)

    def run_main(self, docs, downloads):
        fake = FakeNextRequest({self.PRR: docs}, downloads)
        with mock.patch("urllib.request.urlopen", fake), mock.patch("sys.stderr", io.StringIO()):
            self.mod.main()
        summary = json.loads(self.summary_file.read_text())["new_docs"]
        seen = json.loads(self.seen_file.read_text())
        return fake, {d["id"]: d for d in summary}, seen

    def files_under(self, path):
        return sorted(str(p.relative_to(path)) for p in Path(path).rglob("*") if p.is_file())


class TestMainSeenDocs(OrchestratorTestBase):
    DOCS = [
        {"id": 1, "file_name": "response.pdf"},
        {"id": 2, "file_name": "response.pdf"},
        {"id": 3, "file_name": "b.pdf"},
    ]

    def test_example_from_report(self):
        # Run 1: id3 times out.
        fake, summary, seen = self.run_main(
            self.DOCS, {1: b"one", 2: b"two", 3: socket.timeout("timed out")}
        )
        self.assertEqual(fake.download_requests, [1, 2, 3])
        self.assertTrue(summary[1]["downloaded"])
        self.assertTrue(summary[2]["downloaded"])
        self.assertNotEqual(summary[1]["local_path"], summary[2]["local_path"])
        self.assertEqual(Path(summary[1]["local_path"]).read_bytes(), b"one")
        self.assertEqual(Path(summary[2]["local_path"]).read_bytes(), b"two")
        self.assertFalse(summary[3]["downloaded"])
        self.assertIsNone(summary[3]["local_path"])
        self.assertIn("timed out", summary[3]["error"])
        self.assertEqual(seen[self.PRR], [1, 2])

        # Run 2: id3 is requested again (and only id3), now succeeds.
        fake, summary, seen = self.run_main(self.DOCS, {3: b"bee"})
        self.assertEqual(fake.download_requests, [3])
        self.assertEqual(list(summary), [3])
        self.assertTrue(summary[3]["downloaded"])
        self.assertEqual(Path(summary[3]["local_path"]).read_bytes(), b"bee")
        self.assertEqual(seen[self.PRR], [1, 2, 3])

        # Run 3: nothing left to do.
        fake, summary, seen = self.run_main(self.DOCS, {})
        self.assertEqual(fake.download_requests, [])
        self.assertEqual(summary, {})
        self.assertEqual(seen[self.PRR], [1, 2, 3])
        # Every doc kept its own content.
        prr_dir = self.dl_base / self.PRR
        self.assertEqual(self.files_under(prr_dir), ["1/response.pdf", "2/response.pdf", "3/b.pdf"])
        self.assertEqual((prr_dir / "1" / "response.pdf").read_bytes(), b"one")
        self.assertEqual((prr_dir / "2" / "response.pdf").read_bytes(), b"two")

    def test_failure_that_repeats_stays_in_summary_and_telegram(self):
        self.run_main(self.DOCS, {1: b"one", 2: b"two", 3: socket.timeout("timed out")})
        fake, summary, seen = self.run_main(self.DOCS, {3: socket.timeout("timed out again")})
        self.assertEqual(fake.download_requests, [3])
        self.assertIn(3, summary)
        self.assertFalse(summary[3]["downloaded"])
        self.assertIn("timed out again", summary[3]["error"])
        self.assertEqual(seen[self.PRR], [1, 2])
        self.assertEqual(len(fake.telegram), 1)
        text = fake.telegram[0]["text"]
        self.assertIn("❌ b.pdf", text)
        self.assertIn("1 failed to download, will retry next run", text)

    def test_same_name_in_later_run_does_not_overwrite_or_skip(self):
        self.run_main([{"id": 1, "file_name": "response.pdf"}], {1: b"first"})
        fake, summary, seen = self.run_main(
            [{"id": 1, "file_name": "response.pdf"}, {"id": 2, "file_name": "response.pdf"}],
            {2: b"second"},
        )
        self.assertEqual(fake.download_requests, [2])
        self.assertTrue(summary[2]["downloaded"])
        self.assertEqual(Path(summary[2]["local_path"]).read_bytes(), b"second")
        self.assertEqual((self.dl_base / self.PRR / "1" / "response.pdf").read_bytes(), b"first")
        self.assertEqual(seen[self.PRR], [1, 2])

    def test_partial_download_is_not_counted_and_is_retried(self):
        body = b"0123456789" * 1000
        fake, summary, seen = self.run_main(
            [{"id": 7, "file_name": "big.pdf"}],
            {7: lambda: FakeResponse(body, fail_after=4096)},
        )
        self.assertFalse(summary[7]["downloaded"])
        self.assertEqual(seen[self.PRR], [])
        self.assertEqual(self.files_under(self.dl_base / self.PRR), [])

        fake, summary, seen = self.run_main([{"id": 7, "file_name": "big.pdf"}], {7: body})
        self.assertEqual(fake.download_requests, [7])
        self.assertTrue(summary[7]["downloaded"])
        self.assertEqual(Path(summary[7]["local_path"]).read_bytes(), body)
        self.assertEqual(seen[self.PRR], [7])


class TestDownloadDoc(OrchestratorTestBase):
    def download(self, doc_id, filename, spec):
        fake = FakeNextRequest({}, {doc_id: spec})
        with mock.patch("urllib.request.urlopen", fake):
            result = self.mod.download_doc(doc_id, filename, "cookie", str(self.dl_base))
        return fake, result

    def test_short_body_against_content_length_is_a_failure(self):
        _, (ok, err) = self.download(5, "x.pdf", lambda: FakeResponse(b"abc", headers={"Content-Length": "10"}))
        self.assertFalse(ok)
        self.assertIn("incomplete", err)
        self.assertEqual(self.files_under(self.dl_base), [])

    def test_empty_body_is_a_failure(self):
        _, (ok, err) = self.download(5, "x.pdf", b"")
        self.assertFalse(ok)
        self.assertEqual(self.files_under(self.dl_base), [])

    def test_no_content_length_header_still_works(self):
        _, (ok, path) = self.download(5, "x.pdf", lambda: FakeResponse(b"data", headers={}))
        self.assertTrue(ok)
        self.assertEqual(Path(path).read_bytes(), b"data")

    def test_leftover_partial_file_is_not_treated_as_done(self):
        doc_dir = self.dl_base / "5"
        doc_dir.mkdir(parents=True)
        (doc_dir / ".partial-old").write_bytes(b"half")
        fake, (ok, path) = self.download(5, "x.pdf", b"whole")
        self.assertEqual(fake.download_requests, [5])
        self.assertTrue(ok)
        self.assertEqual(Path(path).read_bytes(), b"whole")

    def test_finished_file_for_same_doc_is_reused_without_request(self):
        _, (ok, path) = self.download(5, "x.pdf", b"whole")
        self.assertTrue(ok)
        fake, (ok2, path2) = self.download(5, "x.pdf", AssertionError("should not download"))
        self.assertEqual(fake.download_requests, [])
        self.assertTrue(ok2)
        self.assertEqual(path2, path)

    def test_odd_filenames_stay_inside_the_doc_folder(self):
        for name in ("..", "", "../../etc/passwd"):
            _, (ok, path) = self.download(9, name, b"z")
            self.assertTrue(ok)
            self.assertEqual(Path(path).parent, self.dl_base / "9")


if __name__ == "__main__":
    unittest.main()
