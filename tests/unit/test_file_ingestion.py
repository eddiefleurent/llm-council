"""Unit tests for file attachment ingestion."""

import io

import pytest
from fastapi import HTTPException, UploadFile

from backend.file_ingestion import MAX_FILE_SIZE_BYTES, extract_attachment_payload


def _make_upload(filename: str, data: bytes) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data), headers=None)


@pytest.mark.asyncio
async def test_extract_text_file_success():
    upload = _make_upload("notes.txt", b"Hello council")
    payload = await extract_attachment_payload(upload)
    assert payload.filename == "notes.txt"
    assert payload.extracted_text == "Hello council"


@pytest.mark.asyncio
async def test_extract_json_file_success():
    upload = _make_upload("data.json", b'{"k": "v"}')
    payload = await extract_attachment_payload(upload)
    assert '"k": "v"' in payload.extracted_text


@pytest.mark.asyncio
async def test_extract_csv_file_success():
    upload = _make_upload("sheet.csv", b"a,b\n1,2\n")
    payload = await extract_attachment_payload(upload)
    assert payload.extracted_text == "a, b\n1, 2"


def _make_pdf() -> bytes:
    stream = b"BT /F1 24 Tf 100 700 Td (Hello PDF) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"

    xref_offset = len(pdf)
    pdf += f"xref\n0 {len(objects) + 1}\n".encode()
    pdf += b"0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode()
    return bytes(pdf)


@pytest.mark.asyncio
async def test_extract_pdf_file_success():
    upload = _make_upload("file.pdf", _make_pdf())
    payload = await extract_attachment_payload(upload)
    assert payload.extracted_text == "Hello PDF"


@pytest.mark.asyncio
async def test_extract_rejects_unsupported_extension():
    upload = _make_upload("archive.zip", b"PK\x03\x04")
    with pytest.raises(HTTPException, match="Unsupported file type"):
        await extract_attachment_payload(upload)


@pytest.mark.asyncio
async def test_extract_rejects_oversized_file():
    upload = _make_upload("big.txt", b"a" * (MAX_FILE_SIZE_BYTES + 1))
    with pytest.raises(HTTPException, match="too large"):
        await extract_attachment_payload(upload)


@pytest.mark.asyncio
async def test_extract_rejects_invalid_json():
    upload = _make_upload("broken.json", b"{bad")
    with pytest.raises(HTTPException, match="Invalid JSON"):
        await extract_attachment_payload(upload)
