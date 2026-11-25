from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from repo_gates import github
from repo_gates.github import ApiError

UNREACHABLE = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n"


class Gh:
    """Stands in for subprocess.run: answers each call with the next (returncode, stdout, stderr)."""

    def __init__(self, *answers: tuple[int, str, str]):
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kwargs):
        self.calls.append(argv)
        code, out, err = self.answers.pop(0)
        return subprocess.CompletedProcess(argv, code, out, err)


class Retry(unittest.TestCase):
    def call(self, gh: Gh, *args, **kwargs):
        self.sleeps: list[float] = []
        with mock.patch("repo_gates.github.subprocess.run", gh), \
                mock.patch("repo_gates.github.time.sleep", self.sleeps.append):
            return github.api(*args, **kwargs)

    def test_a_call_that_could_not_connect_is_repeated_until_it_answers(self):
        gh = Gh((1, "", UNREACHABLE), (1, "", UNREACHABLE), (0, '{"sha": "abc"}', ""))
        self.assertEqual(self.call(gh, "pulls/7/merge", "PUT", {"merge_method": "merge"}), {"sha": "abc"})
        self.assertEqual(len(gh.calls), 3)
        self.assertEqual(self.sleeps, [2, 5])

    def test_a_refused_connection_and_a_tls_timeout_are_repeated(self):
        gh = Gh((1, "", 'Post "https://api.github.com/x": dial tcp 140.82.112.6:443: connect: connection refused\n'),
                (1, "", "net/http: TLS handshake timeout\n"), (0, "[]", ""))
        self.assertEqual(self.call(gh, "branches"), [])
        self.assertEqual(len(gh.calls), 3)

    def test_after_four_failed_connections_the_call_raises(self):
        gh = Gh(*[(1, "", UNREACHABLE)] * 4)
        with self.assertRaises(ApiError) as caught:
            self.call(gh, "branches")
        self.assertIsNone(caught.exception.status)
        self.assertIn("error connecting to api.github.com", str(caught.exception))
        self.assertEqual(len(gh.calls), 4)
        self.assertEqual(self.sleeps, [2, 5, 10])

    def test_an_http_error_is_raised_at_once(self):
        gh = Gh((1, "", "gh: Merge conflict (HTTP 409)\n"))
        with self.assertRaises(ApiError) as caught:
            self.call(gh, "merges", "POST", {"base": "train/abc", "head": "def"})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(gh.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_a_connection_lost_after_the_request_was_sent_is_not_repeated(self):
        gh = Gh((1, "", 'Put "https://api.github.com/x": read tcp 10.0.0.2:5000->140.82.112.6:443: '
                        "read: connection reset by peer\n"))
        with self.assertRaises(ApiError):
            self.call(gh, "pulls/7/merge", "PUT", {"merge_method": "merge"})
        self.assertEqual(len(gh.calls), 1)


if __name__ == "__main__":
    unittest.main()
