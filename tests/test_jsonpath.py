import unittest

from journeywatch.jsonpath import JsonPathError, get_path, json_type_name, matches_type, parse_path


class JsonPathParseTests(unittest.TestCase):
    def test_root_only(self):
        self.assertEqual(parse_path("$"), [])

    def test_simple_properties(self):
        self.assertEqual(parse_path("$.user.id"), [("key", "user"), ("key", "id")])

    def test_dashes_and_digits_in_property(self):
        self.assertEqual(parse_path("$.x-request-id2"), [("key", "x-request-id2")])

    def test_single_quoted_key(self):
        self.assertEqual(parse_path("$['a.b']"), [("key", "a.b")])

    def test_double_quoted_key_with_escape(self):
        self.assertEqual(parse_path('$["a\\"b"]'), [("key", 'a"b')])

    def test_bracket_index(self):
        self.assertEqual(parse_path("$.items[0].id"), [("key", "items"), ("index", 0), ("key", "id")])

    def test_multiple_brackets(self):
        self.assertEqual(parse_path("$['matrix'][1][2]"), [("key", "matrix"), ("index", 1), ("index", 2)])

    def test_empty_quoted_key(self):
        self.assertEqual(parse_path("$['']"), [("key", "")])

    def test_rejects_missing_dollar(self):
        with self.assertRaises(JsonPathError):
            parse_path("user.id")

    def test_rejects_wildcard(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items[*].id")

    def test_rejects_recursive_descent(self):
        with self.assertRaises(JsonPathError):
            parse_path("$..id")

    def test_rejects_filter(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items[?(@.id)]")

    def test_rejects_slice(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items[0:2]")

    def test_rejects_negative_index(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items[-1]")

    def test_rejects_trailing_dot(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items.")

    def test_rejects_unterminated_quote(self):
        with self.assertRaises(JsonPathError):
            parse_path("$['abc]")

    def test_rejects_missing_bracket(self):
        with self.assertRaises(JsonPathError):
            parse_path("$.items[0")

    def test_rejects_missing_quote_close_bracket(self):
        with self.assertRaises(JsonPathError):
            parse_path("$['abc'x]")

    def test_rejects_non_string_and_oversized(self):
        for bad in (None, 123, "$." + "a" * 300):
            with self.assertRaises(JsonPathError):
                parse_path(bad)


class JsonPathGetTests(unittest.TestCase):
    def setUp(self):
        self.doc = {
            "user": {"id": 7, "roles": ["buyer", "tester"], "name": "Test"},
            "a.b": "dotted",
            "empty": None,
            "items": [{"id": "x"}, {"id": "y"}],
            "0": "zero-key",
        }

    def test_root(self):
        self.assertEqual(get_path(self.doc, "$"), (True, self.doc))

    def test_nested_key(self):
        self.assertEqual(get_path(self.doc, "$.user.id"), (True, 7))

    def test_array_index(self):
        self.assertEqual(get_path(self.doc, "$.user.roles[1]"), (True, "tester"))

    def test_array_of_objects(self):
        self.assertEqual(get_path(self.doc, "$.items[0].id"), (True, "x"))

    def test_quoted_dotted_key(self):
        self.assertEqual(get_path(self.doc, "$['a.b']"), (True, "dotted"))

    def test_null_value_exists(self):
        self.assertEqual(get_path(self.doc, "$.empty"), (True, None))

    def test_missing_key(self):
        self.assertEqual(get_path(self.doc, "$.missing"), (False, None))

    def test_missing_nested(self):
        self.assertEqual(get_path(self.doc, "$.user.missing.deep"), (False, None))

    def test_index_out_of_range(self):
        self.assertEqual(get_path(self.doc, "$.user.roles[9]"), (False, None))

    def test_index_on_object(self):
        self.assertEqual(get_path(self.doc, "$.user[0]"), (False, None))

    def test_key_on_array(self):
        self.assertEqual(get_path(self.doc, "$.user.roles.name"), (False, None))

    def test_numeric_key_does_not_index_object(self):
        self.assertEqual(get_path(self.doc, "$.0"), (True, "zero-key"))


class JsonTypeTests(unittest.TestCase):
    def test_type_names(self):
        self.assertEqual(json_type_name(None), "null")
        self.assertEqual(json_type_name(True), "boolean")
        self.assertEqual(json_type_name(3), "integer")
        self.assertEqual(json_type_name(3.5), "number")
        self.assertEqual(json_type_name("x"), "string")
        self.assertEqual(json_type_name([]), "array")
        self.assertEqual(json_type_name({}), "object")

    def test_boolean_is_not_integer(self):
        self.assertFalse(matches_type(True, "integer"))
        self.assertFalse(matches_type(False, "number"))
        self.assertTrue(matches_type(True, "boolean"))

    def test_number_accepts_int_and_float(self):
        self.assertTrue(matches_type(1, "number"))
        self.assertTrue(matches_type(1.5, "number"))
        self.assertFalse(matches_type("1", "number"))

    def test_integer_rejects_float(self):
        self.assertTrue(matches_type(1, "integer"))
        self.assertFalse(matches_type(1.0, "integer"))

    def test_collections_and_null(self):
        self.assertTrue(matches_type([], "array"))
        self.assertTrue(matches_type({}, "object"))
        self.assertTrue(matches_type(None, "null"))
        self.assertFalse(matches_type(None, "object"))


if __name__ == "__main__":
    unittest.main()
