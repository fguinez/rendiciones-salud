"""Tests for the endpoints that show a stored document."""

from __future__ import annotations

import io
from typing import Any

import pillow_heif
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from conftest import fixture_text, render_pdf
from rendiciones.config import Settings


def _upload(client: TestClient, name: str, content: bytes) -> dict[str, Any]:
    client.post("/api/uploads", files=[("files", (name, content))]).raise_for_status()
    [rendicion] = client.get("/api/rendiciones").json()
    return rendicion["documents"][0]


def test_heic_is_served_as_jpeg_for_the_preview(client: TestClient) -> None:
    """Browsers do not show HEIC, so the preview converts it; a PDF has no such preview."""
    heic = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (64, 48), "white")).save(heic, format="HEIF")
    document = _upload(client, "foto.heic", heic.getvalue())

    response = client.get(f"/api/documents/{document['id']}/preview")

    assert document["mime"] == "image/heic"
    assert response.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(response.content)).size == (64, 48)


def test_preview_is_only_for_readable_images(client: TestClient) -> None:
    """Anything else gets an explanation instead of an internal error."""
    broken = _upload(client, "foto.heic", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40)

    response = client.get(f"/api/documents/{broken['id']}/preview")

    assert (response.status_code, response.json()["detail"]) == (415, "No se pudo leer la imagen")


def test_oversized_image_has_no_preview(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image over the pixel limit is explained too, not an internal error."""
    heic = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (64, 48), "white")).save(heic, format="HEIF")
    document = _upload(client, "foto.heic", heic.getvalue())
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)

    response = client.get(f"/api/documents/{document['id']}/preview")

    assert response.status_code == 415


@pytest.mark.parametrize("path", ["file", "preview"])
def test_file_missing_on_disk_is_not_found(
    client: TestClient, settings: Settings, path: str
) -> None:
    """A file deleted outside the app is a 404 that says how to recover it."""
    document = _upload(client, "boleta.pdf", render_pdf(fixture_text("boleta_laboratorio")))
    for stored in settings.files_dir.rglob("*.pdf"):
        stored.unlink()

    response = client.get(f"/api/documents/{document['id']}/{path}")

    assert response.status_code == 404
    assert "vuelve a subirlo" in response.json()["detail"]
