from __future__ import annotations

import math
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from library.services import telemetry


class _FakeRedisPipeline:
    def __init__(self, store: dict[bytes, bytes], key_ttls: dict[str, int]):
        self._store = store
        self._key_ttls = key_ttls
        self._ops: list[tuple] = []

    def hincrby(self, key: str, field: str, amount: int = 1):
        self._ops.append(("hincrby", key, field, int(amount)))
        return self

    def hincrbyfloat(self, key: str, field: str, amount: float = 1.0):
        self._ops.append(("hincrbyfloat", key, field, float(amount)))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(("expire", key, int(ttl)))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            kind = op[0]
            if kind == "hincrby":
                _, _key, field, amount = op
                f_b = field.encode("utf-8")
                cur = int(self._store.get(f_b, b"0"))
                nxt = cur + amount
                self._store[f_b] = str(nxt).encode("utf-8")
                results.append(nxt)
            elif kind == "hincrbyfloat":
                _, _key, field, amount = op
                f_b = field.encode("utf-8")
                cur = float(self._store.get(f_b, b"0"))
                nxt = cur + amount
                self._store[f_b] = repr(nxt).encode("utf-8")
                results.append(nxt)
            elif kind == "expire":
                _, key, ttl = op
                self._key_ttls[key] = ttl
                results.append(True)
        self._ops.clear()
        return results


class _FakeRedisClient:
    def __init__(self):
        self.hashes: dict[str, dict[bytes, bytes]] = {}
        self.ttls: dict[str, int] = {}
        self.pipeline_calls = 0

    def pipeline(self, transaction: bool = False):
        self.pipeline_calls += 1
        store = self.hashes.setdefault(telemetry.DEFAULT_TELEMETRY_REDIS_KEY, {})
        return _FakeRedisPipeline(store, self.ttls)

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        return dict(self.hashes.get(key, {}))

    def delete(self, key: str) -> int:
        existed = 1 if key in self.hashes else 0
        self.hashes.pop(key, None)
        self.ttls.pop(key, None)
        return existed


class TelemetryContractTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        telemetry.reset_telemetry_for_tests()

    def tearDown(self):
        telemetry.reset_telemetry_for_tests()
        super().tearDown()

    def test_frozen_constants(self):
        self.assertEqual(
            telemetry.HTTP_METHODS,
            ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"),
        )
        self.assertEqual(
            telemetry.HTTP_LATENCY_BUCKETS,
            (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
        )
        self.assertEqual(
            telemetry.RQ_QUEUES_TELEMETRY,
            ("default", "search", "notifications", "ocr"),
        )

    def test_http_method_and_status_normalization_and_buckets(self):
        telemetry.record_http_metric("get", 200, 0.01)
        telemetry.record_http_metric(" POST ", 201, 0.03)
        telemetry.record_http_metric("put", 302, 0.25)
        telemetry.record_http_metric("patch", 404, 1.5)
        telemetry.record_http_metric("delete", 503, 15.0)
        telemetry.record_http_metric("head", 101, -0.5)
        telemetry.record_http_metric("options", 600, float("nan"))
        telemetry.record_http_metric("TRACE", 418, 0.5)

        snap = telemetry.read_prometheus_telemetry()
        self.assertEqual(
            snap["http_requests"],
            {
                "GET|2xx": 1,
                "POST|2xx": 1,
                "PUT|3xx": 1,
                "PATCH|4xx": 1,
                "DELETE|5xx": 1,
                "HEAD|other": 1,
                "OPTIONS|other": 1,
                "OTHER|4xx": 1,
            },
        )
        self.assertEqual(snap["http_latency_count"], 8)
        self.assertTrue(math.isfinite(snap["http_latency_sum"]))
        self.assertAlmostEqual(snap["http_latency_sum"], 0.01 + 0.03 + 0.25 + 1.5 + 15.0 + 0.5, places=6)

        buckets = snap["http_latency_buckets"]
        ordered_keys = [str(b) for b in telemetry.HTTP_LATENCY_BUCKETS] + ["+Inf"]
        self.assertEqual(list(buckets.keys()), ordered_keys)

        # Cumulative invariants: monotonic non-decreasing and +Inf equals total count
        prev = 0
        for key in ordered_keys:
            self.assertGreaterEqual(buckets[key], prev)
            prev = buckets[key]
        self.assertEqual(buckets["+Inf"], snap["http_latency_count"])
        self.assertEqual(buckets["+Inf"], sum(snap["http_requests"].values()))

        # Spot-check exact cumulative counts:
        # <= 0.01: get(0.01), head(-0.5->0.0), options(nan->0.0) -> 3
        # <= 0.025: 3
        # <= 0.05: + post(0.03) -> 4
        # <= 0.25: + put(0.25) -> 5
        # <= 0.5: + trace(0.5) -> 6
        # <= 2.5: + patch(1.5) -> 7
        # +Inf: + delete(15.0) -> 8
        self.assertEqual(buckets["0.01"], 3)
        self.assertEqual(buckets["0.025"], 3)
        self.assertEqual(buckets["0.05"], 4)
        self.assertEqual(buckets["0.25"], 5)
        self.assertEqual(buckets["0.5"], 6)
        self.assertEqual(buckets["2.5"], 7)
        self.assertEqual(buckets["10.0"], 7)
        self.assertEqual(buckets["+Inf"], 8)

    def test_rq_ocr_and_libreoffice_metrics_and_reset(self):
        telemetry.record_rq_job_metric("default", "ok", 0.4)
        telemetry.record_rq_job_metric("OCR", "FAILED", 2.1)
        telemetry.record_rq_job_metric("notifications", "retried", None)
        telemetry.record_rq_job_metric("search", "ok", 0.15)
        telemetry.record_rq_job_metric("unknown_queue", "weird_status", 0.5)

        telemetry.record_ocr_metric("ok")
        telemetry.record_ocr_metric("partial")
        telemetry.record_ocr_metric("UNAVAILABLE")
        telemetry.record_ocr_metric("unknown_outcome")

        telemetry.record_libreoffice_metric("ok")
        telemetry.record_libreoffice_metric("timeout")
        telemetry.record_libreoffice_metric("other_error")

        snap = telemetry.read_prometheus_telemetry()
        self.assertEqual(snap["rq_jobs"]["default|ok"], 1)
        self.assertEqual(snap["rq_jobs"]["ocr|failed"], 1)
        self.assertEqual(snap["rq_jobs"]["notifications|retried"], 1)
        self.assertEqual(snap["rq_jobs"]["search|ok"], 1)
        self.assertEqual(snap["rq_jobs"]["default|failed"], 1)

        self.assertAlmostEqual(snap["rq_duration_sum"]["default"], 0.9, places=6)
        self.assertEqual(snap["rq_duration_count"]["default"], 2)
        self.assertEqual(snap["rq_duration_count"]["notifications"], 0)
        self.assertAlmostEqual(snap["rq_duration_sum"]["ocr"], 2.1, places=6)
        self.assertEqual(snap["rq_duration_count"]["ocr"], 1)

        self.assertEqual(snap["ocr_runs"], {"ok": 1, "partial": 1, "unavailable": 1, "failed": 1})
        self.assertEqual(snap["libreoffice_runs"], {"ok": 1, "failed": 1, "timeout": 1})

        telemetry.reset_telemetry_for_tests()
        empty = telemetry.read_prometheus_telemetry()
        self.assertEqual(empty["http_requests"], {})
        self.assertEqual(empty["http_latency_count"], 0)
        self.assertEqual(empty["http_latency_sum"], 0.0)
        self.assertEqual(empty["ocr_runs"], {"ok": 0, "partial": 0, "unavailable": 0, "failed": 0})
        self.assertEqual(empty["libreoffice_runs"], {"ok": 0, "failed": 0, "timeout": 0})

    @override_settings(TELEMETRY_ENABLED=False)
    def test_telemetry_disabled_is_noop(self):
        telemetry.record_http_metric("GET", 200, 0.1)
        telemetry.record_rq_job_metric("default", "ok", 0.2)
        telemetry.record_ocr_metric("ok")
        telemetry.record_libreoffice_metric("ok")
        snap = telemetry.read_prometheus_telemetry()
        self.assertEqual(snap["http_latency_count"], 0)
        self.assertEqual(snap["rq_jobs"]["default|ok"], 0)
        self.assertEqual(snap["ocr_runs"]["ok"], 0)
        self.assertEqual(snap["libreoffice_runs"]["ok"], 0)

    def test_redis_single_pipeline_rtt_and_decoding(self):
        fake_client = _FakeRedisClient()
        fake_redis_mod = SimpleNamespace(from_url=MagicMock(return_value=fake_client))

        with (
            override_settings(TESTING=False, REDIS_CACHE_URL="redis://127.0.0.1:6379/1"),
            patch.dict(sys.modules, {"redis": fake_redis_mod}),
        ):
            telemetry.record_http_metric("GET", 200, 0.04)
            self.assertEqual(fake_client.pipeline_calls, 1)

            telemetry.record_rq_job_metric("ocr", "ok", 1.25)
            self.assertEqual(fake_client.pipeline_calls, 2)

            telemetry.record_ocr_metric("partial")
            telemetry.record_libreoffice_metric("timeout")
            self.assertEqual(fake_client.pipeline_calls, 4)

            self.assertIn(telemetry.DEFAULT_TELEMETRY_REDIS_KEY, fake_client.ttls)
            self.assertGreaterEqual(fake_client.ttls[telemetry.DEFAULT_TELEMETRY_REDIS_KEY], 60)

            snap = telemetry.read_prometheus_telemetry()
            self.assertEqual(snap["http_requests"], {"GET|2xx": 1})
            self.assertEqual(snap["http_latency_buckets"]["0.025"], 0)
            self.assertEqual(snap["http_latency_buckets"]["0.05"], 1)
            self.assertEqual(snap["http_latency_buckets"]["+Inf"], 1)
            self.assertAlmostEqual(snap["http_latency_sum"], 0.04, places=6)
            self.assertEqual(snap["rq_jobs"]["ocr|ok"], 1)
            self.assertAlmostEqual(snap["rq_duration_sum"]["ocr"], 1.25, places=6)
            self.assertEqual(snap["ocr_runs"]["partial"], 1)
            self.assertEqual(snap["libreoffice_runs"]["timeout"], 1)

            telemetry.reset_telemetry_for_tests()
            self.assertEqual(fake_client.hashes, {})

    def test_django_redis_cache_client_path(self):
        fake_client = _FakeRedisClient()
        fake_cache = SimpleNamespace(_cache=SimpleNamespace(get_client=MagicMock(return_value=fake_client)))

        with patch.object(telemetry, "cache", fake_cache):
            telemetry.record_http_metric("POST", 204, 0.08)
            snap = telemetry.read_prometheus_telemetry()

        fake_cache._cache.get_client.assert_called_with(write=True)
        self.assertEqual(fake_client.pipeline_calls, 1)
        self.assertEqual(snap["http_requests"], {"POST|2xx": 1})
        self.assertEqual(snap["http_latency_buckets"]["0.1"], 1)

    def test_fail_open_on_redis_connection_error(self):
        broken_client = MagicMock()
        broken_pipe = MagicMock()
        broken_pipe.execute.side_effect = ConnectionError("redis unreachable")
        broken_client.pipeline.return_value = broken_pipe
        broken_client.hgetall.side_effect = ConnectionError("redis unreachable")
        fake_redis_mod = SimpleNamespace(from_url=MagicMock(return_value=broken_client))

        with (
            override_settings(TESTING=False, REDIS_CACHE_URL="redis://127.0.0.1:6379/1"),
            patch.dict(sys.modules, {"redis": fake_redis_mod}),
        ):
            telemetry.record_http_metric("GET", 500, 0.3)
            telemetry.record_rq_job_metric("default", "failed", 0.7)
            telemetry.record_ocr_metric("failed")
            telemetry.record_libreoffice_metric("failed")
            snap = telemetry.read_prometheus_telemetry()

        # Falls back cleanly to in-process counters without raising
        self.assertEqual(snap["http_requests"], {"GET|5xx": 1})
        self.assertEqual(snap["http_latency_count"], 1)
        self.assertEqual(snap["rq_jobs"]["default|failed"], 1)
        self.assertEqual(snap["ocr_runs"]["failed"], 1)
        self.assertEqual(snap["libreoffice_runs"]["failed"], 1)

    def test_fail_open_when_redis_from_url_raises(self):
        fake_redis_mod = SimpleNamespace(from_url=MagicMock(side_effect=ConnectionError("cannot connect")))

        with (
            override_settings(TESTING=False, REDIS_URL="redis://127.0.0.1:6379/0"),
            patch.dict(sys.modules, {"redis": fake_redis_mod}),
        ):
            telemetry.record_http_metric("GET", 200, 0.02)
            snap = telemetry.read_prometheus_telemetry()

        self.assertEqual(snap["http_requests"], {"GET|2xx": 1})

    def test_thread_safety_under_concurrent_updates(self):
        num_threads = 16
        iters_per_thread = 200
        barrier = threading.Barrier(num_threads)
        errors: list[BaseException] = []

        def worker():
            try:
                barrier.wait(timeout=5)
                for _ in range(iters_per_thread):
                    telemetry.record_http_metric("GET", 200, 0.02)
                    telemetry.record_rq_job_metric("search", "ok", 0.01)
                    telemetry.record_ocr_metric("ok")
                    telemetry.record_libreoffice_metric("ok")
            except BaseException as exc:  # pragma: no cover - assertion below checks empty
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        expected = num_threads * iters_per_thread
        snap = telemetry.read_prometheus_telemetry()
        self.assertEqual(snap["http_requests"]["GET|2xx"], expected)
        self.assertEqual(snap["http_latency_count"], expected)
        self.assertEqual(snap["http_latency_buckets"]["0.025"], expected)
        self.assertEqual(snap["http_latency_buckets"]["+Inf"], expected)
        self.assertEqual(snap["rq_jobs"]["search|ok"], expected)
        self.assertEqual(snap["rq_duration_count"]["search"], expected)
        self.assertEqual(snap["ocr_runs"]["ok"], expected)
        self.assertEqual(snap["libreoffice_runs"]["ok"], expected)

    def test_zero_sql_queries_and_sub_millisecond_inproc_overhead(self):
        # SimpleTestCase forbids any DB queries on 'default', proving 0 SQL queries are executed.
        start = time.perf_counter()
        for _ in range(200):
            telemetry.record_http_metric("GET", 200, 0.015)
            telemetry.record_rq_job_metric("default", "ok", 0.01)
            telemetry.record_ocr_metric("ok")
            telemetry.record_libreoffice_metric("ok")
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed / 200.0, 0.001)
