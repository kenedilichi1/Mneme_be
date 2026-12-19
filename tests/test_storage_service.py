import sys
from unittest.mock import MagicMock

from app.core.storage.storage_service import (
    _LazyStorageService,
    storage_service,
)

# The package attribute `app.core.storage.storage_service` is the proxy object
# (shadowing the submodule name), so grab the real module from sys.modules.
storage_module = sys.modules["app.core.storage.storage_service"]


def test_module_level_storage_service_is_lazy() -> None:
    # Importing the module must not construct a B2 client (MNE-29).
    assert isinstance(storage_service, _LazyStorageService)


def test_proxy_constructs_single_backend_on_first_use(monkeypatch) -> None:
    backend = MagicMock()
    spy = MagicMock(return_value=backend)
    monkeypatch.setattr(storage_module, "B2Storage", spy)

    proxy = _LazyStorageService()
    spy.assert_not_called()

    proxy.get_file_size("k")
    spy.assert_called_once()
    proxy.delete_file("k")
    spy.assert_called_once()  # still a single underlying B2 instance

    backend.get_file_size.assert_called_once_with("k")
    backend.delete_file.assert_called_once_with("k")


# ---------------------------------------------------------------------------
# Bounded downloads: the worker must never pull more than MAX_UPLOAD_BYTES,
# even if the object was overwritten after confirm (the presigned PUT URL
# stays valid and does not sign Content-Length).
# ---------------------------------------------------------------------------


def _stubbed_b2(body: bytes, content_length: int):
    import io

    import boto3
    from botocore.response import StreamingBody
    from botocore.stub import Stubber

    from app.core.storage.b2_storage import B2Storage

    storage = B2Storage.__new__(B2Storage)
    storage.bucket_name = "bucket"
    storage.client = boto3.client(
        "s3",
        region_name="us-west-004",
        aws_access_key_id="k",
        aws_secret_access_key="s",
    )
    stubber = Stubber(storage.client)
    stubber.add_response(
        "get_object",
        {"Body": StreamingBody(io.BytesIO(body), len(body)), "ContentLength": content_length},
        {"Bucket": "bucket", "Key": "key"},
    )
    stubber.activate()
    return storage


def test_download_within_limit_writes_whole_file(tmp_path) -> None:
    storage = _stubbed_b2(b"x" * 10, content_length=10)
    destination = tmp_path / "out"

    storage.download_file_to_path("key", str(destination), max_bytes=10)

    assert destination.read_bytes() == b"x" * 10


def test_download_rejects_declared_oversize_before_reading(tmp_path) -> None:
    import pytest

    from app.core.storage.b2_storage import FileTooLargeError

    storage = _stubbed_b2(b"x" * 11, content_length=11)

    with pytest.raises(FileTooLargeError):
        storage.download_file_to_path("key", str(tmp_path / "out"), max_bytes=10)


def test_download_stops_when_stream_exceeds_limit(tmp_path) -> None:
    """Backstop if the stream is longer than the declared length."""
    import pytest

    from app.core.storage.b2_storage import FileTooLargeError

    storage = _stubbed_b2(b"x" * (3 * 1024 * 1024), content_length=10)
    destination = tmp_path / "out"

    with pytest.raises(FileTooLargeError):
        storage.download_file_to_path("key", str(destination), max_bytes=10)
    assert destination.stat().st_size <= 10


def test_service_download_applies_upload_limit(monkeypatch) -> None:
    from app.core.config import settings
    from app.core.storage.storage_service import StorageService

    backend = MagicMock()
    StorageService(backend).download_file_to_path("key", "/tmp/x")

    backend.download_file_to_path.assert_called_once_with(
        "key", "/tmp/x", max_bytes=settings.MAX_UPLOAD_BYTES
    )
