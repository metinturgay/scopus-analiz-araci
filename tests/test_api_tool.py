"""API test aracının ağ gerektirmeyen parçaları. Çalıştırma: python tests/test_api_tool.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from elsevier_api_test import correspondence_emails, error_text, mask  # noqa: E402

# Elsevier'in örnek yanıtındaki yapı (JSON'a çevrilmiş hali); tek ve çoklu yazışma bloğu
SINGLE = {"abstracts-retrieval-response": {"item": {"bibrecord": {"head": {"correspondence": {
    "person": {"ce:surname": "Torres", "ce:initials": "J."},
    "affiliation": {"@country": "gbr", "organization": [{"$": "University of Cambridge"}]},
    "ce:e-address": {"@type": "email", "$": "jtorres@example.org"},
}}}}}}
MULTI = {"abstracts-retrieval-response": {"item": {"bibrecord": {"head": {"correspondence": [
    {"person": {"ce:surname": "Chen"}, "ce:e-address": {"@type": "email", "$": "chen@x.example"}},
    {"person": {"ce:surname": "Li"}, "ce:e-address": [{"$": "li@y.example"}, {"$": "li2@y.example"}]},
    {"person": {"ce:surname": "Nomail"}},
]}}}}}


def test_single_and_multiple_correspondence():
    assert correspondence_emails(SINGLE) == ["jtorres@example.org"]
    assert correspondence_emails(MULTI) == ["chen@x.example", "li@y.example", "li2@y.example"]
    assert correspondence_emails({}) == []


def test_mask_hides_local_part():
    assert mask("jtorres@example.org") == "j***@example.org"


def test_error_text_hides_key():
    body = {"service-error": {"status": {"statusCode": "AUTHORIZATION_ERROR",
                                         "statusText": "APIKey <SECRET123> with IP address <1.2.3.4> is unrecognized"}}}
    text = error_text(body, ("SECRET123",))
    assert "SECRET123" not in text and "AUTHORIZATION_ERROR" in text and "1.2.3.4" in text
    assert "INVALID" in error_text({"error-response": {"error-code": "INVALID", "error-message": "x"}}, ())


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, "->", repr(exc))
    sys.exit(1 if failed else 0)
