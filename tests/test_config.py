import json
import os
import tempfile
import unittest
from pathlib import Path

from journeywatch.config import (
    ConfigError,
    build_environ,
    load_config,
    load_env_file,
    normalize_config,
    parse_env_text,
)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = load_config()
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertEqual(config["port"], 8765)
        self.assertEqual(config["jitter_fraction"], 0.1)
        self.assertEqual(config["max_workers"], 4)
        self.assertEqual(config["retention_days"], 30)
        self.assertIsNone(config["webhook"])

    def test_relative_database_resolves_against_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"database": "data/jw.db"}), encoding="utf-8")
            config = load_config(path)
            self.assertEqual(Path(config["database"]), Path(tmp).resolve() / "data" / "jw.db")

    def test_absolute_database_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "abs.db"
            config = normalize_config({"database": str(db)})
            self.assertEqual(config["database"], str(db))

    def test_full_valid_config(self):
        config = normalize_config({
            "database": "x.db", "host": "127.0.0.1", "port": 9000, "jitter_fraction": 0.25,
            "max_workers": 8, "reload_seconds": 2, "retention_days": 7,
            "webhook": {"url": "${HOOK_URL}", "secret_env": "HOOK_SECRET", "timeout_seconds": 3},
        })
        self.assertEqual(config["port"], 9000)
        self.assertEqual(config["max_workers"], 8)
        self.assertEqual(config["reload_seconds"], 2.0)
        self.assertEqual(config["webhook"]["secret_env"], "HOOK_SECRET")
        self.assertEqual(config["webhook"]["timeout_seconds"], 3.0)

    def test_literal_webhook_url_allowed(self):
        config = normalize_config({"webhook": {"url": "http://127.0.0.1:9999/hook", "secret_env": "S"}})
        self.assertEqual(config["webhook"]["url"], "http://127.0.0.1:9999/hook")
        self.assertEqual(config["webhook"]["timeout_seconds"], 5.0)

    def test_unknown_top_level_field(self):
        with self.assertRaises(ConfigError):
            normalize_config({"unknown": 1})

    def test_invalid_scalars(self):
        bad_configs = [
            {"port": 0}, {"port": 70000}, {"port": True}, {"port": 1.5},
            {"jitter_fraction": -0.1}, {"jitter_fraction": 0.9}, {"jitter_fraction": "x"},
            {"max_workers": 0}, {"max_workers": 17},
            {"reload_seconds": 0.1}, {"retention_days": 0}, {"retention_days": 1.5},
            {"database": ""}, {"host": ""},
        ]
        for bad in bad_configs:
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                normalize_config(bad)

    def test_webhook_validation(self):
        bad = [
            "nope",
            {"url": "ftp://x", "secret_env": "S"},
            {"url": "http://ok", "secret_env": "not a name!"},
            {"url": "http://ok", "secret_env": "S", "extra": 1},
            {"url": "http://ok", "secret_env": "S", "timeout_seconds": 0},
            {"url": "http://ok\nX: y", "secret_env": "S"},
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(ConfigError):
                normalize_config({"webhook": item})

    def test_config_file_missing_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_config(Path(tmp) / "missing.json")
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(bad)
            array = Path(tmp) / "array.json"
            array.write_text("[]", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(array)


class EnvFileTests(unittest.TestCase):
    def test_parse_basic_and_comments(self):
        values = parse_env_text(
            "# comment\n"
            "\n"
            "PLAIN=http://127.0.0.1:8089/path\n"
            "export EXPORTED=value\n"
            "SPACED = hello world  # trailing comment\n"
        )
        self.assertEqual(values["PLAIN"], "http://127.0.0.1:8089/path")
        self.assertEqual(values["EXPORTED"], "value")
        self.assertEqual(values["SPACED"], "hello world")

    def test_parse_quoted_values(self):
        values = parse_env_text(
            "SINGLE='keep # hash and ${NOT_RESOLVED}'\n"
            'DOUBLE="line1\\nline2 # not a comment"\n'
            'EMPTY=""\n'
        )
        self.assertEqual(values["SINGLE"], "keep # hash and ${NOT_RESOLVED}")
        self.assertEqual(values["DOUBLE"], "line1\nline2 # not a comment")
        self.assertEqual(values["EMPTY"], "")

    def test_parse_invalid_lines(self):
        bad = [
            "NO_EQUALS",
            "1BAD=value",
            "BAD NAME=value",
            "SINGLE='unterminated",
            'DOUBLE="unterminated',
            'DOUBLE="bad \\q escape"',
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ConfigError) as ctx:
                parse_env_text(text)
                self.assertNotIn("unterminated", str(ctx.exception))

    def test_load_env_file_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("A=1\nB=two\n", encoding="utf-8")
            self.assertEqual(load_env_file(path), {"A": "1", "B": "two"})
            with self.assertRaises(ConfigError):
                load_env_file(Path(tmp) / "missing.env")

    def test_build_environ_process_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("A=from-file\nB=from-file\n", encoding="utf-8")
            env = build_environ(path, base={"A": "from-process", "PATH": os.environ.get("PATH", "")})
            self.assertEqual(env["A"], "from-process")
            self.assertEqual(env["B"], "from-file")

    def test_build_environ_without_file(self):
        env = build_environ(None, base={"X": "1"})
        self.assertEqual(env, {"X": "1"})


if __name__ == "__main__":
    unittest.main()
