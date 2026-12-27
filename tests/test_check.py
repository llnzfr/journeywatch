import json
import tempfile
import unittest
from pathlib import Path

from journeywatch.check import (
    CheckError,
    check_digest,
    load_check_dir,
    load_check_file,
    normalize_check,
    raw_load,
)
from tests.helpers import make_raw_check, make_step


def valid_raw(**overrides):
    steps = overrides.pop("steps", [make_step("ping", "http://example.test/health")])
    return make_raw_check(steps, **overrides)


class NormalizeDefaultsTests(unittest.TestCase):
    def test_minimal_check_defaults(self):
        check = normalize_check(valid_raw())
        self.assertEqual(check["version"], 1)
        self.assertEqual(check["name"], "demo-check")
        self.assertEqual(check["interval_seconds"], 60.0)
        self.assertEqual(check["timeout_seconds"], 2.0)
        self.assertEqual(check["failure_threshold"], 2)
        self.assertEqual(check["success_threshold"], 1)
        self.assertFalse(check["follow_redirects"])
        self.assertEqual(check["tags"], [])
        self.assertEqual(check["variables"], {})
        step = check["steps"][0]
        self.assertEqual(step["method"], "GET")
        self.assertEqual(step["name"], "ping")
        self.assertEqual(step["headers"], {})
        self.assertEqual(step["query"], {})
        self.assertFalse(step["has_json"])
        self.assertIsNone(step["json"])
        self.assertIsNone(step["body"])
        self.assertFalse(step["always_run"])
        self.assertEqual(step["extract"], [])
        self.assertEqual(step["expect"]["status"], list(range(200, 300)))
        self.assertIsNone(step["expect"]["max_duration_ms"])
        self.assertEqual(step["expect"]["body_contains"], [])
        self.assertEqual(step["expect"]["body_regex"], [])
        self.assertEqual(step["expect"]["json_path"], [])

    def test_digest_is_stable_across_key_order(self):
        one = normalize_check(valid_raw(interval_seconds=30, tags=["b", "a"]))
        two = normalize_check(valid_raw(interval_seconds=30, tags=["b", "a"]))
        self.assertEqual(check_digest(one), check_digest(two))
        self.assertEqual(len(check_digest(one)), 64)
        three = normalize_check(valid_raw(interval_seconds=31, tags=["b", "a"]))
        self.assertNotEqual(check_digest(one), check_digest(three))

    def test_normalized_values(self):
        check = normalize_check(valid_raw(
            interval_seconds=0.1, timeout_seconds=60, failure_threshold=1, success_threshold=20,
            tags=["a", "a", "b"], variables={"user_id": 42, "flag": True, "ratio": 1.5, "label": "x"},
        ))
        self.assertEqual(check["interval_seconds"], 0.1)
        self.assertEqual(check["timeout_seconds"], 60.0)
        self.assertEqual(check["failure_threshold"], 1)
        self.assertEqual(check["success_threshold"], 20)
        self.assertEqual(check["tags"], ["a", "b"])
        self.assertEqual(check["variables"], {"user_id": "42", "flag": "true", "ratio": "1.5", "label": "x"})

    def test_does_not_mutate_input(self):
        raw = valid_raw()
        snapshot = json.dumps(raw, sort_keys=True)
        normalize_check(raw)
        self.assertEqual(json.dumps(raw, sort_keys=True), snapshot)


class TopLevelValidationTests(unittest.TestCase):
    def test_rejects_non_mapping(self):
        for value in ([], "x", 1, None):
            with self.assertRaises(CheckError):
                normalize_check(value)

    def test_version(self):
        for bad in (None, 0, 2, "1", True):
            raw = valid_raw()
            if bad is None:
                del raw["version"]
            else:
                raw["version"] = bad
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(raw)

    def test_unknown_field(self):
        raw = valid_raw()
        raw["extra"] = True
        with self.assertRaises(CheckError) as ctx:
            normalize_check(raw)
        self.assertIn("extra", str(ctx.exception))

    def test_name_rules(self):
        for bad in ("", "A", "a", "UPPER", "has space", "-leading", "bad/slash", "x" * 65, 12, None):
            raw = valid_raw()
            if bad is None:
                del raw["name"]
            else:
                raw["name"] = bad
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(raw)
        for good in ("ab", "a1", "check-out_1", "x" * 64):
            raw = valid_raw(name=good)
            self.assertEqual(normalize_check(raw)["name"], good)

    def test_description_rules(self):
        raw = valid_raw(description="x" * 501)
        with self.assertRaises(CheckError):
            normalize_check(raw)
        raw = valid_raw(description=123)
        with self.assertRaises(CheckError):
            normalize_check(raw)

    def test_interval_and_timeout_bounds(self):
        cases = [
            ("interval_seconds", 0.09), ("interval_seconds", 86401), ("interval_seconds", "60"),
            ("interval_seconds", True), ("interval_seconds", float("nan")), ("interval_seconds", float("inf")),
            ("timeout_seconds", 0.04), ("timeout_seconds", 60.1), ("timeout_seconds", False),
        ]
        for field, bad in cases:
            with self.subTest(field=field, bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(**{field: bad}))

    def test_threshold_bounds(self):
        for field in ("failure_threshold", "success_threshold"):
            for bad in (0, 21, 1.5, True, "2"):
                with self.subTest(field=field, bad=bad), self.assertRaises(CheckError):
                    normalize_check(valid_raw(**{field: bad}))

    def test_follow_redirects_must_be_bool(self):
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(follow_redirects="yes"))

    def test_tags_validation(self):
        for bad in ("tag", ["ok", ""], ["ok", 12], ["x" * 33], [""], [f"t{i}" for i in range(11)]):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(tags=bad))

    def test_variables_validation(self):
        for bad in ({"1bad": "x"}, {"bad-name": "x"}, {"ok": ["x"]}, {"ok": {"a": 1}}, {"ok": None}, {"ok": "x\ny"}, ["x"]):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(variables=bad))
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(variables={f"v{i}": "x" for i in range(51)}))

    def test_steps_list_validation(self):
        for bad in ([], None, "x", [make_step("s1", "http://example.test/")] * 51):
            raw = valid_raw()
            raw["steps"] = bad
            with self.subTest(bad_type=type(bad)), self.assertRaises(CheckError):
                normalize_check(raw)


class StepValidationTests(unittest.TestCase):
    def test_duplicate_step_ids(self):
        steps = [make_step("dup", "http://example.test/a"), make_step("dup", "http://example.test/b")]
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=steps))

    def test_step_id_rules(self):
        for bad in ("", "1st", "Upper", "has space", "x" * 41, None):
            raw = valid_raw(steps=[make_step(bad, "http://example.test/")])
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(raw)

    def test_unknown_step_field(self):
        step = make_step("s1", "http://example.test/")
        step["mystery"] = 1
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[step]))

    def test_method_rules(self):
        self.assertEqual(normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", method="post")]))["steps"][0]["method"], "POST")
        for bad in ("TRACE", "FETCH", 12, None):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", method=bad)]))

    def test_url_rules(self):
        good = ["http://example.test/", "https://example.test/a?b=1", "{{base_url}}/path", "${BASE_URL}/path", "http://x/{{id}}"]
        for url in good:
            self.assertEqual(normalize_check(valid_raw(steps=[make_step("s1", url)]))["steps"][0]["url"], url)
        bad = ["", "/relative", "ftp://example.test/", "http://example.test/a b", "{{base_url}}/has space", "http://x/\n", 12, None, "http://x/" + "a" * 2048]
        for url in bad:
            with self.subTest(url=url), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", url)]))

    def test_headers_validation(self):
        ok = make_step("s1", "http://example.test/", headers={"Authorization": "Bearer {{token}}", "X-Count": 5})
        normalized = normalize_check(valid_raw(steps=[ok]))["steps"][0]
        self.assertEqual(normalized["headers"], {"Authorization": "Bearer {{token}}", "X-Count": "5"})
        bad_headers = [
            {"Bad Header": "x"}, {"X": "a\nb"}, {"X": "a\rb"}, {"X": {"a": 1}}, {"X": None},
            {"X": "v", "x": "v"}, {"": "v"}, [("X", "v")],
        ]
        for headers in bad_headers:
            with self.subTest(headers=headers), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", headers=headers)]))
        with self.assertRaises(CheckError):
            maybe = make_step("s1", "http://example.test/")
            maybe["headers"] = {f"X-H{i}": "v" for i in range(31)}
            normalize_check(valid_raw(steps=[maybe]))

    def test_query_validation(self):
        step = make_step("s1", "http://example.test/", query={"page": 2, "q": "{{term}}"})
        normalized = normalize_check(valid_raw(steps=[step]))["steps"][0]
        self.assertEqual(normalized["query"], {"page": "2", "q": "{{term}}"})
        for bad in ({"": "x"}, {"k": {"a": 1}}, {"k": None}, "k=v", {f"k{i}": "v" for i in range(31)}):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", query=bad)]))

    def test_json_and_body(self):
        step = make_step("s1", "http://example.test/", method="POST", json={"a": 1, "b": [True, None, "{{x}}"]})
        normalized = normalize_check(valid_raw(steps=[step]))["steps"][0]
        self.assertTrue(normalized["has_json"])
        self.assertEqual(normalized["json"], {"a": 1, "b": [True, None, "{{x}}"]})
        body_step = make_step("s1", "http://example.test/", method="POST", body="a=1&b=2\n")
        normalized = normalize_check(valid_raw(steps=[body_step]))["steps"][0]
        self.assertFalse(normalized["has_json"])
        self.assertEqual(normalized["body"], "a=1&b=2\n")
        both = make_step("s1", "http://example.test/", method="POST", json={"a": 1}, body="x")
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[both]))
        head_json = make_step("s1", "http://example.test/", method="HEAD", json={"a": 1})
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[head_json]))
        head_body = make_step("s1", "http://example.test/", method="HEAD", body="x")
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[head_body]))
        huge = make_step("s1", "http://example.test/", method="POST", body="x" * 200001)
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[huge]))
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", method="POST", body={"a": 1})]))

    def test_always_run_must_be_bool(self):
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", always_run="yes")]))


class ExpectValidationTests(unittest.TestCase):
    def test_status_forms(self):
        step = make_step("s1", "http://example.test/", expect={"status": 201})
        self.assertEqual(normalize_check(valid_raw(steps=[step]))["steps"][0]["expect"]["status"], [201])
        step = make_step("s1", "http://example.test/", expect={"status": [503, 200, 503]})
        self.assertEqual(normalize_check(valid_raw(steps=[step]))["steps"][0]["expect"]["status"], [200, 503])
        for bad in (99, 600, [], [200, "x"], True, {}, None):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"status": bad})]))

    def test_unknown_expect_field(self):
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"cookies": []})]))

    def test_max_duration_bounds(self):
        for good in (0.1, 5000):
            step = make_step("s1", "http://example.test/", expect={"max_duration_ms": good})
            self.assertEqual(normalize_check(valid_raw(steps=[step]))["steps"][0]["expect"]["max_duration_ms"], float(good))
        for bad in (0, -1, 600001, "100", True):
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"max_duration_ms": bad})]))

    def test_body_contains_and_regex(self):
        step = make_step("s1", "http://example.test/", expect={"body_contains": "ok", "body_regex": "a+b"})
        expect = normalize_check(valid_raw(steps=[step]))["steps"][0]["expect"]
        self.assertEqual(expect["body_contains"], ["ok"])
        self.assertEqual(expect["body_regex"], ["a+b"])
        for bad in ([""], [""], "ok"):
            if bad == "ok":
                continue
            with self.subTest(bad=bad), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"body_contains": bad})]))
        for pattern in ("(", "[a-", "(a+)+", "(x*)*"):
            with self.subTest(pattern=pattern), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"body_regex": pattern})]))

    def test_json_path_rules(self):
        rules = [
            {"path": "$.a", "exists": True},
            {"path": "$.b", "equals": 1},
            {"path": "$.c", "not_equals": "bad"},
            {"path": "$.d", "type": "array"},
            {"path": "$['x.y']", "type": "object", "exists": True},
        ]
        step = make_step("s1", "http://example.test/", expect={"json_path": rules})
        normalized = normalize_check(valid_raw(steps=[step]))["steps"][0]["expect"]["json_path"]
        self.assertEqual(len(normalized), 5)
        single = make_step("s1", "http://example.test/", expect={"json_path": {"path": "$.ok", "equals": True}})
        self.assertIsInstance(normalize_check(valid_raw(steps=[single]))["steps"][0]["expect"]["json_path"], list)

    def test_json_path_rule_errors(self):
        bad_rules = [
            {"path": "$.a"},
            {"path": "a", "exists": True},
            {"path": "$.a", "exists": "yes"},
            {"path": "$.a", "type": "decimal"},
            {"path": "$.a", "unknown": 1},
            {"path": "", "equals": 1},
            "not a dict",
        ]
        for rule in bad_rules:
            with self.subTest(rule=rule), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"json_path": [rule]})]))
        for bad in ([], "x", [{"path": "$.a", "equals": 1}] * 31):
            with self.subTest(bad_type=type(bad)), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", expect={"json_path": bad})]))


class ExtractValidationTests(unittest.TestCase):
    def test_valid_extract_forms(self):
        extracts = [
            {"name": "token", "from": "json_path", "path": "$.token"},
            {"name": "sid", "from": "header", "header": "X-Session"},
            {"name": "num", "from": "regex", "pattern": r"token=([a-z0-9]+)"},
            {"name": "whole", "from": "regex", "pattern": r"[0-9]+"},
            {"name": "explicit", "from": "regex", "pattern": r"(a)(b)", "group": 2},
            {"name": "code", "from": "status"},
            {"name": "raw", "from": "body"},
        ]
        step = make_step("s1", "http://example.test/", extract=extracts)
        normalized = normalize_check(valid_raw(steps=[step]))["steps"][0]["extract"]
        by_name = {item["name"]: item for item in normalized}
        self.assertEqual(by_name["num"]["group"], 1)
        self.assertEqual(by_name["whole"]["group"], 0)
        self.assertEqual(by_name["explicit"]["group"], 2)
        self.assertEqual(by_name["token"]["path"], "$.token")

    def test_extract_errors(self):
        bad_items = [
            {"name": "x", "from": "cookie"},
            {"name": "1bad", "from": "status"},
            {"name": "x", "from": "json_path"},
            {"name": "x", "from": "json_path", "path": "bad"},
            {"name": "x", "from": "json_path", "path": "$.a", "extra": 1},
            {"name": "x", "from": "header", "header": "Bad Header"},
            {"name": "x", "from": "header", "header": "X", "path": "$.a"},
            {"name": "x", "from": "regex", "pattern": "("},
            {"name": "x", "from": "regex", "pattern": "(a)", "group": 2},
            {"name": "x", "from": "regex", "pattern": "(a)", "group": -1},
            {"name": "x", "from": "regex", "pattern": "(a+)+ "},
            {"name": "x", "from": "status", "path": "$.a"},
            "nope",
        ]
        for item in bad_items:
            with self.subTest(item=item), self.assertRaises(CheckError):
                normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", extract=[item])]))

    def test_duplicate_extract_name(self):
        extracts = [
            {"name": "token", "from": "json_path", "path": "$.a"},
            {"name": "token", "from": "status"},
        ]
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", extract=extracts)]))

    def test_extract_cannot_shadow_static_variable(self):
        extracts = [{"name": "token", "from": "status"}]
        with self.assertRaises(CheckError) as ctx:
            normalize_check(valid_raw(variables={"token": "static"}, steps=[make_step("s1", "http://example.test/", extract=extracts)]))
        self.assertIn("token", str(ctx.exception))

    def test_extract_count_limit(self):
        extracts = [{"name": f"v{i}", "from": "status"} for i in range(21)]
        with self.assertRaises(CheckError):
            normalize_check(valid_raw(steps=[make_step("s1", "http://example.test/", extract=extracts)]))


class FileLoadingTests(unittest.TestCase):
    def test_raw_load_json_and_yaml(self):
        self.assertEqual(raw_load('{"a": 1}'), {"a": 1})
        self.assertEqual(raw_load("a: 1\nb: [x, y]\n"), {"a": 1, "b": ["x", "y"]})

    def test_load_json_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "check.json"
            payload = valid_raw(name="json-check")
            path.write_text(json.dumps(payload), encoding="utf-8")
            check = load_check_file(path)
            self.assertEqual(check["name"], "json-check")

    def test_load_yaml_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "check.yaml"
            path.write_text(
                "version: 1\n"
                "name: yaml-check\n"
                "interval_seconds: 15\n"
                "tags: [alpha, beta]\n"
                "variables:\n"
                "  base_url: \"http://127.0.0.1:9\"\n"
                "steps:\n"
                "  - id: ping\n"
                "    url: \"{{base_url}}/health\"\n"
                "    json:\n"
                "      nested: {a: 1, b: [true, null, \"x\"]}\n"
                "    expect:\n"
                "      status: [200, 204]\n"
                "      json_path:\n"
                "        - path: \"$.a\"\n"
                "          equals: 1\n"
                "    extract:\n"
                "      - name: code\n"
                "        from: status\n",
                encoding="utf-8",
            )
            check = load_check_file(path)
            self.assertEqual(check["name"], "yaml-check")
            self.assertEqual(check["interval_seconds"], 15.0)
            self.assertEqual(check["variables"], {"base_url": "http://127.0.0.1:9"})
            step = check["steps"][0]
            self.assertEqual(step["method"], "GET")
            self.assertEqual(step["json"], {"nested": {"a": 1, "b": [True, None, "x"]}})
            self.assertEqual(step["expect"]["status"], [200, 204])
            self.assertEqual(step["expect"]["json_path"], [{"path": "$.a", "equals": 1}])

    def test_load_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(CheckError):
                load_check_file(root / "missing.yaml")
            bad_json = root / "bad.json"
            bad_json.write_text("{broken", encoding="utf-8")
            with self.assertRaises(CheckError):
                load_check_file(bad_json)
            bad_yaml = root / "bad.yaml"
            bad_yaml.write_text("version: 1\nname: [unterminated\n", encoding="utf-8")
            with self.assertRaises(CheckError):
                load_check_file(bad_yaml)
            anchors = root / "anchors.yaml"
            anchors.write_text("version: 1\nname: &x anchored\nsteps: []\n", encoding="utf-8")
            with self.assertRaises(CheckError):
                load_check_file(anchors)
            scalar_root = root / "scalar.yaml"
            scalar_root.write_text("- just\n- a list\n", encoding="utf-8")
            with self.assertRaises(CheckError) as ctx:
                load_check_file(scalar_root)
            self.assertIn("mapping", str(ctx.exception))

    def test_load_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "one.json").write_text(json.dumps(valid_raw(name="one-check")), encoding="utf-8")
            (root / "two.yml").write_text("version: 1\nname: two-check\nsteps:\n  - id: ping\n    url: https://example.test/\n", encoding="utf-8")
            (root / "notes.txt").write_text("ignored", encoding="utf-8")
            (root / ".hidden.yaml").write_text("not: [valid", encoding="utf-8")
            result = load_check_dir(root)
            self.assertEqual([c["name"] for c in result["checks"]], ["one-check", "two-check"])
            self.assertEqual(result["errors"], [])
            self.assertEqual(set(result["by_name"]), {"one-check", "two-check"})
            self.assertEqual(Path(result["files"]["one-check"]).name, "one.json")

    def test_load_directory_collects_errors_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.json").write_text(json.dumps(valid_raw(name="same-check")), encoding="utf-8")
            (root / "b.json").write_text(json.dumps(valid_raw(name="same-check")), encoding="utf-8")
            (root / "c.yaml").write_text("version: 2\nname: broken\nsteps: []\n", encoding="utf-8")
            result = load_check_dir(root)
            self.assertEqual([c["name"] for c in result["checks"]], ["same-check"])
            self.assertEqual(len(result["errors"]), 2)
            errors = " ".join(err["error"] for err in result["errors"])
            self.assertIn("duplicate check name", errors)
            self.assertIn("version must be 1", errors)

    def test_load_directory_missing_or_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                load_check_dir(root / "nope")
            file_path = root / "f.json"
            file_path.write_text("{}", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                load_check_dir(file_path)


if __name__ == "__main__":
    unittest.main()
