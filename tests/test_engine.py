import json
import re
import socket
import time
import unittest

from journeywatch import __version__
from journeywatch.engine import JourneyVariables, execute_journey, interpolate_text, sanitize_text
from tests.helpers import TEST_EMAIL, TEST_PASSWORD, TestAPI, make_check, make_step


def iso_now_re():
    return r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class EngineTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = TestAPI().start()
        cls.base = cls.api.base_url

    @classmethod
    def tearDownClass(cls):
        cls.api.stop()

    def run_check(self, steps, env=None, **overrides):
        check = make_check(steps, **overrides)
        return execute_journey(check, {} if env is None else env)


class EngineBasicsTests(EngineTestBase):
    def test_simple_get_and_result_shape(self):
        result = self.run_check([make_step("ping", self.base + "/health")], name="shape-check", tags=["a"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["watermark"], "llnzfr")
        self.assertEqual(result["tool"], "journeywatch")
        self.assertEqual(result["version"], __version__)
        self.assertEqual(result["check"], "shape-check")
        self.assertEqual(result["tags"], ["a"])
        self.assertIsNone(result["failed_step"])
        self.assertIsNone(result["error"])
        self.assertRegex(result["started_at"], iso_now_re())
        self.assertRegex(result["finished_at"], iso_now_re())
        self.assertIsInstance(result["duration_ms"], float)
        step = result["steps"][0]
        self.assertTrue(step["ok"])
        self.assertFalse(step["skipped"])
        self.assertEqual(step["status_code"], 200)
        self.assertEqual(step["method"], "GET")
        self.assertEqual(step["extracted"], [])
        self.assertIsNone(step["error"])
        self.assertGreater(step["response_bytes"], 0)
        self.assertEqual(set(step), {"id", "name", "method", "url_template", "ok", "skipped", "status_code", "duration_ms", "error", "response_bytes", "extracted"})

    def test_default_status_accepts_2xx(self):
        for code in (200, 201, 204):
            with self.subTest(code=code):
                result = self.run_check([make_step("s", f"{self.base}/status/{code}")])
                self.assertTrue(result["ok"], result)

    def test_default_status_rejects_3xx_without_following(self):
        result = self.run_check([make_step("s", self.base + "/redirect")])
        self.assertFalse(result["ok"])
        self.assertEqual(result["steps"][0]["status_code"], 302)
        self.assertIn("status 302", result["error"])

    def test_explicit_status_list(self):
        result = self.run_check([make_step("s", self.base + "/status/503", expect={"status": [200, 503]})])
        self.assertTrue(result["ok"])
        result = self.run_check([make_step("s", self.base + "/status/201", expect={"status": [200, 204]})])
        self.assertFalse(result["ok"])
        self.assertIn("status 201 not in allowed [200, 204]", result["error"])

    def test_head_request(self):
        result = self.run_check([make_step("s", self.base + "/echo", method="HEAD")])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"][0]["response_bytes"], 0)

    def test_text_body_and_default_content_type(self):
        step = make_step(
            "s", self.base + "/echo", method="POST", body="a=1\nb=two",
            expect={"json_path": [{"path": "$.body", "equals": "a=1\nb=two"}, {"path": "$.method", "equals": "POST"}]},
        )
        result = self.run_check([step])
        self.assertTrue(result["ok"], result)
        # Inspect the echoed content-type through a second step using extraction.
        steps = [
            make_step("echo", self.base + "/echo", method="POST", body="a=1\nb=two",
                      extract=[{"name": "ctype", "from": "json_path", "path": "$.headers.content-type"}]),
            make_step("check", self.base + "/echo", headers={"X-Ctype": "{{ctype}}"},
                      expect={"json_path": [{"path": "$.headers.x-ctype", "equals": "text/plain; charset=utf-8"}]}),
        ]
        self.assertTrue(self.run_check(steps)["ok"])

    def test_json_body_preserves_types_and_sets_content_type(self):
        steps = [
            make_step("echo", self.base + "/echo", method="POST",
                      json={"a": 1, "flag": True, "nothing": None, "nested": {"list": [1, "x"], "ratio": 1.5}, "text": "{{label}}"},
                      extract=[{"name": "ctype", "from": "json_path", "path": "$.headers.content-type"}]),
            make_step("verify", self.base + "/echo", headers={"X-Ctype": "{{ctype}}"},
                      expect={"json_path": [
                          {"path": "$.headers.x-ctype", "equals": "application/json"},
                      ]}),
        ]
        check = make_check(steps, variables={"label": "hello"})
        echo_check = execute_journey(check, {})
        self.assertTrue(echo_check["ok"], echo_check)
        # Now assert directly on the echoed JSON types using a single check with a second echo.
        result = self.run_check(
            [make_step("echo", self.base + "/echo", method="POST",
                       json={"a": 1, "flag": True, "nothing": None, "nested": {"list": [1, "x"], "ratio": 1.5}})], name="types-check"
        )
        self.assertTrue(result["ok"])
        # Assert echoed shapes with expected rules (the echo response nests the payload under $.json).
        assert_step = make_step("assert", self.base + "/echo", method="POST",
                                json={"a": 1, "flag": True, "nothing": None, "nested": {"list": [1, "x"], "ratio": 1.5}},
                                expect={"json_path": [
                                    {"path": "$.json.a", "equals": 1, "type": "integer"},
                                    {"path": "$.json.flag", "equals": True, "type": "boolean"},
                                    {"path": "$.json.nothing", "equals": None, "type": "null"},
                                    {"path": "$.json.nested.list", "equals": [1, "x"], "type": "array"},
                                    {"path": "$.json.nested.ratio", "equals": 1.5, "type": "number"},
                                ]})
        assert_result = self.run_check([assert_step], name="assert-check")
        self.assertTrue(assert_result["ok"], assert_result)

    def test_headers_sent_and_defaults(self):
        result = self.run_check([
            make_step("s", self.base + "/echo", headers={"X-Custom": "hello world"},
                      expect={"json_path": [
                          {"path": "$.headers.x-custom", "equals": "hello world"},
                          {"path": "$.headers.accept", "equals": "*/*"},
                      ]}),
        ])
        self.assertTrue(result["ok"], result)
        first = self.run_check([make_step("s", self.base + "/echo", extract=[{"name": "ua", "from": "json_path", "path": "$.headers.user-agent"}])])
        self.assertTrue(first["ok"])
        second = self.run_check([
            make_step("s", self.base + "/echo", headers={"User-Agent": "custom-agent"},
                      expect={"json_path": [{"path": "$.headers.user-agent", "equals": "custom-agent"}]}),
        ])
        self.assertTrue(second["ok"], second)

    def test_query_encoding_and_interpolation(self):
        step = make_step("s", self.base + "/echo", query={"q": "a b&c", "page": 2, "flag": "{{flag}}"},
                         expect={"json_path": [
                             {"path": "$.query.q", "equals": "a b&c"},
                             {"path": "$.query.page", "equals": "2"},
                             {"path": "$.query.flag", "equals": "true"},
                         ]})
        result = self.run_check([step], variables={"flag": True})
        self.assertTrue(result["ok"], result)

    def test_follow_redirects_true_and_loop_failure(self):
        explicit = self.run_check([make_step("s", self.base + "/redirect", expect={"status": 302})])
        self.assertTrue(explicit["ok"])
        followed = self.run_check(
            [make_step("s", self.base + "/redirect", expect={"status": 200,
                       "json_path": [{"path": "$.status", "equals": "ok"}]})],
            follow_redirects=True,
        )
        self.assertTrue(followed["ok"], followed)
        loop = self.run_check([make_step("s", self.base + "/loop", expect={"status": 200})], follow_redirects=True)
        self.assertFalse(loop["ok"])
        self.assertEqual(loop["steps"][0]["status_code"], 302)

    def test_timeout_fails_sanitized(self):
        result = self.run_check([make_step("s", self.base + "/slow?ms=700")], timeout_seconds=0.1)
        self.assertFalse(result["ok"])
        step = result["steps"][0]
        self.assertIsNone(step["status_code"])
        self.assertIn("request failed", step["error"])
        self.assertLess(len(step["error"]), 300)

    def test_max_duration_ms_failure(self):
        step = make_step("s", self.base + "/slow?ms=120", expect={"max_duration_ms": 5})
        result = self.run_check([step])
        self.assertFalse(result["ok"])
        self.assertEqual(result["steps"][0]["status_code"], 200)
        self.assertIn("exceeds 5.0ms", result["error"])

    def test_connection_refused_sanitized(self):
        secret = "very-secret-token-value"
        port = free_port()
        result = self.run_check([make_step("s", f"http://127.0.0.1:{port}/echo?token=${{API_SECRET}}")], env={"API_SECRET": secret})
        self.assertFalse(result["ok"])
        self.assertIsNone(result["steps"][0]["status_code"])
        self.assertIn("request failed", result["error"])
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn(str(port), result["error"])

    def test_large_response_is_truncated(self):
        step = make_step("s", self.base + "/big", expect={"status": 200, "body_regex": "^x+$"})
        result = self.run_check([step])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"][0]["response_bytes"], 1_048_576)

    def test_empty_204_body(self):
        result = self.run_check([make_step("s", self.base + "/status/204", expect={"status": 204, "body_regex": "^$"})])
        self.assertTrue(result["ok"], result)
        bad = self.run_check([make_step("s", self.base + "/status/204", expect={"status": 204, "json_path": {"path": "$.a", "exists": True}})])
        self.assertFalse(bad["ok"])
        self.assertIn("not valid JSON", bad["error"])


class InterpolationAndSecretsTests(EngineTestBase):
    def test_missing_env_and_unknown_variable(self):
        missing = self.run_check([make_step("s", self.base + "/echo?x=${NO_SUCH_ENV_VAR}")])
        self.assertFalse(missing["ok"])
        self.assertIn("environment variable NO_SUCH_ENV_VAR is not set", missing["error"])
        self.assertIsNone(missing["steps"][0]["status_code"])
        unknown = self.run_check([make_step("s", self.base + "/echo", headers={"X": "{{nope}}"})])
        self.assertFalse(unknown["ok"])
        self.assertIn("unknown variable 'nope'", unknown["error"])

    def test_env_default_and_env_wins(self):
        step = make_step("s", "${MISSING_BASE_URL:-%s}/health" % self.base)
        self.assertTrue(self.run_check([step])["ok"])
        step = make_step("s", "${API_BASE}/health")
        self.assertTrue(self.run_check([step], env={"API_BASE": self.base})["ok"])

    def test_missing_env_in_expectation(self):
        step = make_step("s", self.base + "/text", expect={"body_contains": ["${MISSING_EXPECT_ENV}"]})
        result = self.run_check([step])
        self.assertFalse(result["ok"])
        self.assertIn("body_contains setup failed", result["error"])
        self.assertIn("MISSING_EXPECT_ENV", result["error"])

    def test_relative_or_bad_scheme_after_interpolation(self):
        relative = self.run_check([make_step("s", "{{base}}/health")], variables={"base": "/relative"})
        self.assertFalse(relative["ok"])
        self.assertIn("absolute http:// or https://", relative["error"])
        ftp = self.run_check([make_step("s", "{{base}}/health")], variables={"base": "ftp://example.test"})
        self.assertFalse(ftp["ok"])
        self.assertIn("absolute http:// or https://", ftp["error"])

    def test_header_crlf_injection_blocked_and_sanitized(self):
        secret = "evil-value\r\nX-Injected: yes"
        result = self.run_check([make_step("s", self.base + "/echo", headers={"X-Auth": "Bearer ${TOKEN}"})], env={"TOKEN": secret})
        self.assertFalse(result["ok"])
        step = result["steps"][0]
        self.assertIn("forbidden", step["error"])
        self.assertNotIn("X-Injected", step["error"])
        self.assertNotIn("evil-value", json.dumps(result))

    def test_sanitize_text_masks_longest_and_caps(self):
        text = "prefix abc123456 and abc123 and short"
        out = sanitize_text(text, {"abc123", "abc123456"})
        self.assertEqual(out, "prefix [REDACTED] and [REDACTED] and short")
        self.assertEqual(sanitize_text(None, set()), "")
        capped = sanitize_text("y" * 5000, set())
        self.assertEqual(len(capped), 1200)
        self.assertTrue(capped.endswith("..."))

    def test_extracted_value_cannot_inject_env_placeholder(self):
        # The API returns the literal string ${JOURNEY_SECRET}; it must be sent literally.
        secret = "top-secret-env-value"
        steps = [
            make_step("get", self.base + "/inject", extract=[{"name": "value", "from": "json_path", "path": "$.value"}]),
            make_step("echo", self.base + "/echo", headers={"X-Probe": "{{value}}"}),
        ]
        result = self.run_check(steps, env={"JOURNEY_SECRET": secret})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.api.state["last_echo"]["headers"].get("x-probe"), "${JOURNEY_SECRET}")
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotIn(secret, self.api.state["last_echo"]["headers"].get("x-probe", ""))

    def test_env_value_cannot_inject_variable_placeholder(self):
        result = self.run_check(
            [make_step("s", self.base + "/echo", headers={"X-Tpl": "${TPL}"})],
            env={"TPL": "{{user_id}}"},
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.api.state["last_echo"]["headers"].get("x-tpl"), "{{user_id}}")

    def test_static_variable_with_env_reference(self):
        result = self.run_check(
            [make_step("s", "{{base}}/health", expect={"json_path": [{"path": "$.status", "equals": "ok"}]})],
            env={"API_ORIGIN": self.base}, variables={"base": "${API_ORIGIN}"},
        )
        self.assertTrue(result["ok"], result)
        result = self.run_check([make_step("s", "{{base}}/health")], variables={"base": "${NO_SUCH_ORIGIN}"})
        self.assertFalse(result["ok"])
        self.assertIn("NO_SUCH_ORIGIN", result["error"])

    def test_interpolate_text_combined_single_pass(self):
        variables = JourneyVariables({"base": "${ORIGIN}", "plain": "v"})
        env = {"ORIGIN": "http://example.test"}
        secrets = set()
        self.assertEqual(interpolate_text("{{base}}/x/${MISSING:-d}/{{plain}}", variables, env, secrets), "http://example.test/x/d/v")
        self.assertIn("http://example.test", secrets)
        self.assertEqual(variables["base"], "http://example.test")


class ExtractionTests(EngineTestBase):
    def test_full_chained_journey(self):
        steps = [
            make_step("login", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": "${PASSWORD}"},
                      extract=[
                          {"name": "token", "from": "json_path", "path": "$.token"},
                          {"name": "user_id", "from": "json_path", "path": "$.user.id"},
                          {"name": "session", "from": "header", "header": "X-Session"},
                          {"name": "request_id", "from": "header", "header": "X-Request-Id"},
                          {"name": "expires", "from": "regex", "pattern": r'"expires_in":([0-9]+)'},
                          {"name": "score", "from": "json_path", "path": "$.score"},
                          {"name": "active", "from": "json_path", "path": "$.active"},
                          {"name": "code", "from": "status"},
                          {"name": "roles", "from": "json_path", "path": "$.roles"},
                      ]),
            make_step("create", self.base + "/orders", method="POST",
                      headers={"Authorization": "Bearer {{token}}", "X-Session": "{{session}}", "X-Request-Id": "{{request_id}}"},
                      json={"sku": "SKU-1", "quantity": 2, "customer_id": "{{user_id}}"},
                      expect={"status": 201, "json_path": [
                          {"path": "$.created", "equals": True},
                          {"path": "$.order.customer_id", "equals": "7"},
                          {"path": "$.order.quantity", "equals": 2},
                      ]},
                      extract=[{"name": "order_id", "from": "json_path", "path": "$.order.id"}]),
            make_step("verify", self.base + "/orders/{{order_id}}", headers={"Authorization": "Bearer {{token}}"},
                      expect={"json_path": [{"path": "$.order.sku", "equals": "SKU-1"}]}),
            make_step("echo_values", self.base + "/echo", query={"u": "{{user_id}}", "e": "{{expires}}", "s": "{{score}}", "a": "{{active}}", "c": "{{code}}", "r": "{{roles}}"},
                      expect={"json_path": [
                          {"path": "$.query.u", "equals": "7"},
                          {"path": "$.query.e", "equals": "3600"},
                          {"path": "$.query.s", "equals": "9.5"},
                          {"path": "$.query.a", "equals": "true"},
                          {"path": "$.query.c", "equals": "200"},
                          {"path": "$.query.r", "equals": '["buyer","tester"]'},
                      ]}),
            make_step("cleanup", self.base + "/orders/{{order_id}}", method="DELETE", headers={"Authorization": "Bearer {{token}}"},
                      always_run=True, expect={"status": 204}),
        ]
        result = self.run_check(steps, env={"PASSWORD": TEST_PASSWORD})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"][0]["extracted"], ["token", "user_id", "session", "request_id", "expires", "score", "active", "code", "roles"])
        self.assertEqual(result["steps"][1]["extracted"], ["order_id"])
        serialized = json.dumps(result)
        self.assertNotIn(TEST_PASSWORD, serialized)
        self.assertNotIn("tok-", serialized)
        self.assertTrue(all(step["ok"] for step in result["steps"]))
        self.assertTrue(all("url" not in step or step.get("url_template") for step in result["steps"]))

    def test_extract_json_path_from_non_json_fails(self):
        step = make_step("s", self.base + "/bad-json", extract=[{"name": "x", "from": "json_path", "path": "$.a"}])
        result = self.run_check([step])
        self.assertFalse(result["ok"])
        self.assertIn("not valid JSON", result["error"])

    def test_extract_missing_path_and_null_value_fail(self):
        steps = [
            make_step("login", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                      extract=[{"name": "missing", "from": "json_path", "path": "$.nope"}]),
        ]
        result = self.run_check(steps)
        self.assertFalse(result["ok"])
        self.assertIn("JSON path not found", result["error"])
        steps = [
            make_step("login", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                      extract=[{"name": "nothing", "from": "json_path", "path": "$.nothing"}]),
        ]
        result = self.run_check(steps)
        self.assertFalse(result["ok"])
        self.assertIn("value is null", result["error"])

    def test_extract_missing_header_and_regex_failures(self):
        result = self.run_check([make_step("s", self.base + "/health", extract=[{"name": "x", "from": "header", "header": "X-Nope"}])])
        self.assertFalse(result["ok"])
        self.assertIn("response header not found: X-Nope", result["error"])
        result = self.run_check([make_step("s", self.base + "/text", extract=[{"name": "x", "from": "regex", "pattern": r"absent=(\d+)"}])])
        self.assertFalse(result["ok"])
        self.assertIn("did not match", result["error"])
        # Default group 1 does not participate -> error; explicit group 2 works.
        bad = self.run_check([make_step("s", self.base + "/text", extract=[{"name": "x", "from": "regex", "pattern": r"(zzz)?token=([a-z0-9]+)"}])])
        self.assertFalse(bad["ok"])
        self.assertIn("did not capture", bad["error"])
        good = self.run_check([
            make_step("s", self.base + "/text", extract=[{"name": "tok", "from": "regex", "pattern": r"(zzz)?token=([a-z0-9]+)", "group": 2}]),
            make_step("v", self.base + "/echo", headers={"X-Tok": "{{tok}}"}, expect={"json_path": [{"path": "$.headers.x-tok", "equals": "abc123"}]}),
        ])
        self.assertTrue(good["ok"], good)

    def test_extract_raw_body_and_status(self):
        steps = [
            make_step("raw", self.base + "/text", extract=[{"name": "raw", "from": "body"}, {"name": "code", "from": "status"}]),
            make_step("echo", self.base + "/echo", method="POST", body="{{raw}}",
                      headers={"X-Status": "{{code}}"},
                      expect={"json_path": [{"path": "$.body", "equals": "hello journeywatch token=abc123"}, {"path": "$.headers.x-status", "equals": "200"}]}),
        ]
        self.assertTrue(self.run_check(steps)["ok"])

    def test_extract_value_too_long(self):
        step = make_step("s", self.base + "/big", extract=[{"name": "raw", "from": "body"}])
        result = self.run_check([step])
        self.assertFalse(result["ok"])
        self.assertIn("too long", result["error"])
        self.assertLess(len(result["error"]), 200)
        self.assertNotIn("xxxx", result["error"])


class AssertionTests(EngineTestBase):
    def test_body_contains(self):
        step = make_step("s", self.base + "/text", expect={"body_contains": ["hello", "${EXPECTED}"]})
        self.assertTrue(self.run_check([step], env={"EXPECTED": "journeywatch"})["ok"])
        bad = self.run_check([make_step("s", self.base + "/text", expect={"body_contains": ["hello", "absent"]})])
        self.assertFalse(bad["ok"])
        self.assertIn("body does not contain expected text", bad["error"])

    def test_body_regex(self):
        good = self.run_check([make_step("s", self.base + "/text", expect={"body_regex": [r"token=[a-z0-9]+", r"^hello"]})])
        self.assertTrue(good["ok"], good)
        bad = self.run_check([make_step("s", self.base + "/text", expect={"body_regex": r"token=\d+"})])
        self.assertFalse(bad["ok"])
        self.assertIn("does not match expected regex", bad["error"])
        # Compiles on raw text, becomes invalid after interpolation.
        weird = self.run_check([make_step("s", self.base + "/text", expect={"body_regex": "${OPEN}(abc)"})], env={"OPEN": "("})
        self.assertFalse(weird["ok"])
        self.assertIn("invalid pattern after interpolation", weird["error"])

    def test_json_path_assertions_pass(self):
        step = make_step("s", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                         expect={"json_path": [
                             {"path": "$.user.id", "equals": 7, "type": "integer"},
                             {"path": "$.active", "equals": True, "type": "boolean"},
                             {"path": "$.score", "type": "number"},
                             {"path": "$.roles", "equals": ["buyer", "tester"], "type": "array"},
                             {"path": "$.nothing", "type": "null", "exists": True},
                             {"path": "$.token", "exists": True},
                             {"path": "$.missing", "exists": False},
                             {"path": "$.missing", "not_equals": "x"},
                             {"path": "$.user.name", "not_equals": "Other"},
                             {"path": "$.user.name", "equals": "${EXPECTED_NAME}"},
                             {"path": "$.expires_in", "equals": 3600, "type": "number"},
                         ]})
        result = self.run_check([step], env={"EXPECTED_NAME": "Test User"})
        self.assertTrue(result["ok"], result)

    def test_json_path_failures(self):
        cases = [
            ({"path": "$.user.id", "equals": 8}, "does not equal"),
            ({"path": "$.user.id", "type": "string"}, "does not have type string"),
            ({"path": "$.score", "type": "integer"}, "does not have type integer"),
            ({"path": "$.missing", "exists": True}, "exists=false, expected true"),
            ({"path": "$.user", "exists": False}, "exists=true, expected false"),
            ({"path": "$.active", "not_equals": True}, "equals a forbidden value"),
            ({"path": "$.missing", "equals": 1}, "does not equal"),
        ]
        for rule, fragment in cases:
            with self.subTest(rule=rule):
                step = make_step("s", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                                 expect={"json_path": [rule]})
                result = self.run_check([step])
                self.assertFalse(result["ok"])
                self.assertIn(fragment, result["error"])

    def test_json_path_invalid_json_body(self):
        result = self.run_check([make_step("s", self.base + "/bad-json", expect={"json_path": {"path": "$.a", "exists": True}})])
        self.assertFalse(result["ok"])
        self.assertIn("response body is not valid JSON", result["error"])

    def test_equals_expected_secret_not_leaked(self):
        secret = "supersecret-ttl"
        step = make_step("s", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                         expect={"json_path": [{"path": "$.expires_in", "equals": "wrong-${API_SECRET}"}]})
        result = self.run_check([step], env={"API_SECRET": secret})
        self.assertFalse(result["ok"])
        self.assertNotIn(secret, json.dumps(result))

    def test_many_failures_are_capped(self):
        rules = [{"path": f"$.field{i}", "exists": True} for i in range(10)]
        step = make_step("s", self.base + "/health", expect={"json_path": rules})
        result = self.run_check([step])
        self.assertFalse(result["ok"])
        self.assertIn("(+2 more)", result["error"])


class AlwaysRunTests(EngineTestBase):
    def test_failure_skips_remaining_steps_and_runs_cleanup(self):
        steps = [
            make_step("login", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
                      extract=[{"name": "token", "from": "json_path", "path": "$.token"}]),
            make_step("create", self.base + "/orders", method="POST", headers={"Authorization": "Bearer {{token}}"},
                      json={"sku": "SKU-X", "quantity": 1},
                      extract=[{"name": "order_id", "from": "json_path", "path": "$.order.id"}]),
            make_step("verify", self.base + "/orders/{{order_id}}", headers={"Authorization": "Bearer {{token}}"}, expect={"status": 201}),
            make_step("after", self.base + "/health"),
            make_step("cleanup", self.base + "/orders/{{order_id}}", method="DELETE", headers={"Authorization": "Bearer {{token}}"},
                      always_run=True, expect={"status": 204}),
        ]
        result = self.run_check(steps)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], "verify")
        self.assertIn("status 200 not in allowed [201]", result["error"])
        by_id = {step["id"]: step for step in result["steps"]}
        self.assertFalse(by_id["verify"]["ok"])
        self.assertTrue(by_id["after"]["skipped"])
        self.assertFalse(by_id["after"]["ok"])
        self.assertIsNone(by_id["after"]["status_code"])
        self.assertEqual(by_id["after"]["duration_ms"], 0.0)
        self.assertFalse(by_id["cleanup"]["skipped"])
        self.assertTrue(by_id["cleanup"]["ok"], by_id["cleanup"])
        self.assertFalse(any(order["sku"] == "SKU-X" for order in self.api.state["orders"].values()))

    def test_cleanup_failure_does_not_replace_first_failure(self):
        steps = [
            make_step("login", self.base + "/login", method="POST", json={"email": TEST_EMAIL, "password": "wrong-password"}),
            make_step("create", self.base + "/orders", method="POST", json={"sku": "SKU-X", "quantity": 1}),
            make_step("cleanup", self.base + "/orders/{{order_id}}", method="DELETE", always_run=True, expect={"status": 204}),
        ]
        result = self.run_check(steps)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], "login")
        self.assertIn("status 401", result["error"])
        by_id = {step["id"]: step for step in result["steps"]}
        self.assertTrue(by_id["create"]["skipped"])
        self.assertFalse(by_id["cleanup"]["skipped"])
        self.assertFalse(by_id["cleanup"]["ok"])
        self.assertIn("unknown variable 'order_id'", by_id["cleanup"]["error"])
        self.assertNotIn("cleanup", result["error"])

    def test_cleanup_failure_when_main_steps_pass(self):
        steps = [
            make_step("health", self.base + "/health"),
            make_step("cleanup", self.base + "/status/500", always_run=True, expect={"status": 200}),
        ]
        result = self.run_check(steps)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], "cleanup")
        self.assertIn("status 500", result["error"])

    def test_all_steps_continue_after_cleanup_only(self):
        steps = [
            make_step("one", self.base + "/health"),
            make_step("cleanup", self.base + "/echo", method="DELETE", always_run=True),
            make_step("two", self.base + "/health"),
        ]
        result = self.run_check(steps)
        self.assertTrue(result["ok"], result)
        self.assertEqual([s["id"] for s in result["steps"]], ["one", "cleanup", "two"])
        self.assertEqual(result["steps"][1]["status_code"], 200)


if __name__ == "__main__":
    unittest.main()
