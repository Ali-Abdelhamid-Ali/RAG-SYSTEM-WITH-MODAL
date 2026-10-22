"""Disk-backed File accessor double with Frappe's optional text decoding."""
from io import BytesIO

import pytest
from pypdf import PdfWriter


@pytest.fixture(params=['text_pdf', 'binary_pdf', 'utf8_text', 'large'])
def file_payload(request):
    if request.param == 'utf8_text':
        return 'University notes: محاضرة\r\n'.encode('utf-8')
    if request.param == 'large':
        return b'large\r\n' * (1_048_576 // 7)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    stream = BytesIO()
    writer.write(stream)
    content = stream.getvalue()
    if request.param == 'text_pdf':
        # Same length preserves the actual PDF's xref offsets.
        content = content.replace(b'%\xe2\xe3\xcf\xd3', b'%abcd')
        content.decode('utf-8')
    else:
        with pytest.raises(UnicodeDecodeError):
            content.decode('utf-8')
    return content


def disk_content(path, *, encodings=('utf-8',)):
    content = path.read_bytes()
    for encoding in encodings:
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            pass
    return content
