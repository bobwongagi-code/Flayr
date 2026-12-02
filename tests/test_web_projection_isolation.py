"""Bad optional analysis metadata must not hide other tasks from the API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from scripts import web_app as web


class WebProjectionIsolationTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(web.os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = web.JobStore(Path(temporary.name).resolve())
        self.addCleanup(self.store._executor.shutdown, wait=True, cancel_futures=True)

    def job(self, job_id, analysis, owner="owner-a"):
        run = self.store.jobs_root / job_id / "run"
        run.mkdir(parents=True)
        (run / "analysis.json").write_bytes(analysis)
        job = {
            "id": job_id,
            "owner_id": owner,
            "workspace_id": "local",
            "status": "failed",
            "run_dir": str(run),
            "created_at": web.utc_now(),
        }
        self.store.jobs[job_id] = job
        return job

    def test_invalid_optional_metadata_falls_back_without_mutating_source_or_state(
        self,
    ):
        for index, payload in enumerate(
            (b"\xffinvalid encoding", b'{"analysis_scope":', b"[]", b"null")
        ):
            with self.subTest(payload=payload):
                job = self.job(f"job-bad-{index}", payload)
                before = dict(job)
                public = self.store.public(job)
                self.assertFalse(public["strategy_level"])
                self.assertEqual(public["status"], "failed")
                self.assertEqual(public["report_url"], "")
                self.assertEqual(public["creator_report_url"], "")
                self.assertEqual(job, before)
                self.assertEqual(
                    (Path(job["run_dir"]) / "analysis.json").read_bytes(), payload
                )

    def test_healthy_strategy_scope_survives_and_does_not_grant_publication(self):
        job = self.job("job-good", b'{"analysis_scope":{"level":"strategy"}}')
        public = self.store.public(job)
        self.assertTrue(public["strategy_level"])
        self.assertEqual(public["status"], "failed")
        self.assertEqual(public["report_url"], "")
        self.assertEqual(public["creator_report_url"], "")

    def test_strategy_badge_reuses_only_the_same_readable_file_version(self):
        job = self.job("job-badge", b'{"analysis_scope":{"level":"strategy"}}')
        run = Path(job["run_dir"])
        path = run / "analysis.json"
        with mock.patch.object(web.json, "load", wraps=json.load) as parse:
            self.assertTrue(self.store._strategy_level(run))
            self.assertTrue(self.store._strategy_level(run))
            warm_reads = 2 if web.sys.platform == "win32" else 1
            self.assertEqual(parse.call_count, warm_reads)
            with mock.patch.object(Path, "open", side_effect=PermissionError):
                self.assertFalse(self.store._strategy_level(run))

            original = path.stat()
            other = run / "replacement"
            other.write_bytes(b'{"analysis_scope":{"level":"evidence"}}')
            web.os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
            other.replace(path)
            self.assertFalse(self.store._strategy_level(run))
            self.assertEqual(parse.call_count, warm_reads + 1)
            path.write_bytes(b'{"analysis_scope":{"level":"strategy"},"n":1}')
            self.assertTrue(self.store._strategy_level(run))
            path.write_bytes(b"{")
            self.assertFalse(self.store._strategy_level(run))
            path.unlink()
            self.assertFalse(self.store._strategy_level(run))

    def test_badge_cache_is_bounded_and_eviction_rechecks_the_source(self):
        dirs = [Path(self.job(str(i), b"{}")["run_dir"]) for i in range(3)]
        with mock.patch.object(web, "SCOPE_CACHE_LIMIT", 2), mock.patch.object(
            web.json, "load", wraps=json.load
        ) as parse:
            for run in (*dirs, dirs[0]):
                self.assertFalse(self.store._strategy_level(run))
            self.assertEqual(len(self.store._strategy_cache), 0 if web.sys.platform == "win32" else 2)
            self.assertEqual(parse.call_count, 4)

    def test_windows_same_version_fields_do_not_hide_an_in_place_edit(self):
        run = Path(self.job("same-size", b'{"analysis_scope":{"level":"strategy"}}')["run_dir"])
        path = run / "analysis.json"
        original = path.stat()
        with mock.patch.object(web.sys, "platform", "win32"), mock.patch.object(
            web.os, "fstat", return_value=original
        ):
            self.assertTrue(self.store._strategy_level(run))
            path.write_bytes(b'{"analysis_scope":{"level":"evidence"}}')
            web.os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(original.st_size, path.stat().st_size)
            self.assertFalse(self.store._strategy_level(run))
            self.assertFalse(self.store._strategy_cache)

    def test_scoped_poll_refreshes_only_visible_progress(self):
        visible = self.job("visible", b"{}")
        hidden = self.job("hidden", b"{}", owner="another-owner")
        visible["status"] = hidden["status"] = "running"
        with mock.patch.object(web, "progress_for_run", return_value=(18, "phase")) as progress:
            rows = self.store.all(owner_id="owner-a", workspace_id="local")
            self.assertEqual([row["id"] for row in rows], ["visible"])
            progress.assert_called_once_with(Path(visible["run_dir"]))
            self.assertNotIn("progress", hidden)

    def test_progress_without_terminal_markers_does_not_parse_analysis(self):
        run = Path(self.job("progress", b'{"analysis_run_state":"completed"}')["run_dir"])
        with mock.patch.object(web, "_analysis_state", wraps=web._analysis_state) as read:
            self.assertNotEqual(web.progress_for_run(run)[0], 100)
            read.assert_not_called()
            (run / web.SUCCESS_MANIFEST_NAME).touch()
            self.assertEqual(web.progress_for_run(run)[0], 100)
            read.assert_called_once_with(run)

    def test_withdrawn_terminal_marker_does_not_report_completion(self):
        for state, name in (("completed", web.SUCCESS_MANIFEST_NAME), ("degraded", "degraded_manifest.json")):
            with self.subTest(state=state):
                run = Path(self.job(state, json.dumps({"analysis_run_state": state}).encode())["run_dir"])
                marker = run / name
                marker.touch()
                for report in ("bd_report.html", "creator_report.html"):
                    (run / report).write_text("<html></html>", encoding="utf-8")
                self.assertEqual(web.progress_for_run(run)[0], 100)
                read_state = web._analysis_state

                def withdraw(directory):
                    result = read_state(directory)
                    marker.unlink()
                    return result

                with mock.patch.object(web, "_analysis_state", side_effect=withdraw):
                    self.assertNotEqual(web.progress_for_run(run)[0], 100)

    def test_http_list_and_details_survive_one_corrupt_job_and_keep_owner_scope(self):
        self.job("job-bad", b"\xffinvalid encoding")
        self.job("job-good", b'{"analysis_scope":{"level":"strategy"}}')
        self.job("job-other", b"\xffinvalid private metadata", owner="owner-b")
        server = web.FlayrServer(("127.0.0.1", 0), self.store)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        cookie = web._signed_client_cookie("owner-a", server.client_cookie_secret)
        opener = build_opener(ProxyHandler({}))

        def get(path):
            request = Request(
                base + path, headers={"Cookie": f"{web.CLIENT_COOKIE_NAME}={cookie}"}
            )
            return opener.open(request, timeout=3)

        try:
            with get("/api/jobs") as response:
                self.assertEqual(response.status, 200)
                jobs = {job["id"]: job for job in json.load(response)["jobs"]}
            self.assertEqual(set(jobs), {"job-bad", "job-good"})
            self.assertFalse(jobs["job-bad"]["strategy_level"])
            self.assertTrue(jobs["job-good"]["strategy_level"])
            for path in (
                "/api/jobs/job-bad",
                "/api/workspaces/local/jobs/job-bad",
            ):
                with get(path) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["id"], "job-bad")
            with self.assertRaises(HTTPError) as caught:
                get("/api/jobs/job-other")
            self.assertEqual(caught.exception.code, 404)
            self.assertNotIn("run_dir", jobs["job-bad"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
