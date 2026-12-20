"""Tests for the S3 proxy signer's prefix-scoped ListObjectsV2 support:
the `_list_xml` serializer and the `do_GET` routing/guard for list requests
(object GET/HEAD is unchanged; listing is confined to `_LIST_PREFIXES`)."""
import io
from datetime import datetime, timezone

import pytest

from praktika.infrastructure.native import s3_proxy_signer as sig


class _FakeS3:
    def __init__(self, resp=None, calls=None):
        self._resp = resp or {}
        self.calls = calls if calls is not None else []

    def list_objects_v2(self, **kw):
        self.calls.append(kw)
        return self._resp

    def get_object(self, **kw):
        self.calls.append(kw)
        return {"Body": _Body(b"hello"), "ContentType": "text/plain"}


class _Body:
    def __init__(self, data):
        self._data = data

    def iter_chunks(self, n):
        yield self._data

    def close(self):
        pass


class _FakeHandler(sig._Handler):
    """A _Handler with the socket machinery stubbed so do_GET can be driven
    directly and its response captured."""

    def __init__(self, path):
        self.path = path
        self.headers = {}
        self.status = None
        self.sent_headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.sent_headers[k] = v

    def end_headers(self):
        pass

    @property
    def body(self):
        return self.wfile.getvalue()


@pytest.fixture
def scoped(monkeypatch):
    """Allow bucket `b`, listing confined to `component-logs/`."""
    monkeypatch.setattr(sig, "_ALLOWED", {"b"})
    monkeypatch.setattr(sig, "_LIST_PREFIXES", ("component-logs/",))


def _run(path, s3, monkeypatch):
    monkeypatch.setattr(sig, "_S3", s3)
    h = _FakeHandler(path)
    h.do_GET()
    return h


def test_list_xml_serializes_contents_and_truncation():
    resp = {
        "KeyCount": 1,
        "MaxKeys": 1000,
        "IsTruncated": True,
        "NextContinuationToken": "tok&x",
        "Contents": [
            {
                "Key": "component-logs/component=workflow-orchestrator/a&b.parquet",
                "LastModified": datetime(2026, 12, 20, 12, 16, 18, tzinfo=timezone.utc),
                "ETag": '"abc"',
                "Size": 42,
                "StorageClass": "STANDARD",
            }
        ],
    }
    xml = sig._list_xml(resp, "b", "component-logs/", "")
    assert xml.startswith("<?xml")
    assert "<Name>b</Name>" in xml
    assert "<IsTruncated>true</IsTruncated>" in xml
    # XML-special chars are escaped (key and token both carry an ampersand).
    assert "a&amp;b.parquet" in xml
    assert "<NextContinuationToken>tok&amp;x</NextContinuationToken>" in xml
    assert "<Size>42</Size>" in xml
    assert "<LastModified>2026-12-20T12:16:18.000Z</LastModified>" in xml


def test_list_request_allowed_prefix_returns_xml(scoped, monkeypatch):
    s3 = _FakeS3({"KeyCount": 0, "MaxKeys": 1000, "IsTruncated": False})
    h = _run(
        "/b?list-type=2&prefix=component-logs/component=workflow-orchestrator/",
        s3,
        monkeypatch,
    )
    assert h.status == 200
    assert h.sent_headers["Content-Type"] == "application/xml"
    assert b"<ListBucketResult" in h.body
    assert s3.calls[0]["Prefix"] == "component-logs/component=workflow-orchestrator/"


def test_list_request_passes_through_pagination_params(scoped, monkeypatch):
    s3 = _FakeS3({"KeyCount": 0, "MaxKeys": 2, "IsTruncated": False})
    _run(
        "/b?list-type=2&prefix=component-logs/x/&continuation-token=CT&delimiter=/&max-keys=2",
        s3,
        monkeypatch,
    )
    call = s3.calls[0]
    assert call["ContinuationToken"] == "CT"
    assert call["Delimiter"] == "/"
    assert call["MaxKeys"] == 2


def test_list_request_outside_allowed_prefix_is_forbidden(scoped, monkeypatch):
    s3 = _FakeS3()
    h = _run("/b?list-type=2&prefix=PRs/189/", s3, monkeypatch)
    assert h.status == 403
    assert s3.calls == []  # never reaches S3


def test_list_request_without_prefix_is_forbidden(scoped, monkeypatch):
    # No prefix => would list the whole bucket; refused.
    s3 = _FakeS3()
    h = _run("/b?list-type=2", s3, monkeypatch)
    assert h.status == 403
    assert s3.calls == []


def test_list_request_on_unallowed_bucket_is_forbidden(scoped, monkeypatch):
    s3 = _FakeS3()
    h = _run("/other?list-type=2&prefix=component-logs/", s3, monkeypatch)
    assert h.status == 403
    assert s3.calls == []


def test_listing_disabled_when_no_prefixes_configured(monkeypatch):
    # Default posture: _LIST_PREFIXES empty => every list is refused.
    monkeypatch.setattr(sig, "_ALLOWED", {"b"})
    monkeypatch.setattr(sig, "_LIST_PREFIXES", ())
    s3 = _FakeS3()
    h = _run("/b?list-type=2&prefix=component-logs/", s3, monkeypatch)
    assert h.status == 403
    assert s3.calls == []


def test_object_get_still_served(scoped, monkeypatch):
    # A normal object GET (no list-type) is unaffected by the list path.
    s3 = _FakeS3()
    h = _run("/b/component-logs/component=x/i-1-123.parquet", s3, monkeypatch)
    assert h.status == 200
    assert h.body == b"hello"
    assert s3.calls[0]["Key"] == "component-logs/component=x/i-1-123.parquet"
