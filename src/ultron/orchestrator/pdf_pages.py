"""Text-only report reader run by the evidence worker in an isolated child."""

import json
import sys


def pages(data):
    try:
        import pypdfium2 as pdf
    except ImportError:
        import io

        import pdfplumber

        with pdfplumber.open(io.BytesIO(data), pages=[1, 2, 3]) as doc:
            for page in doc.pages:
                yield page.extract_text()[:20000]
        return

    with pdf.PdfDocument(data) as doc:
        for number in range(min(32, len(doc))):
            page = doc[number]
            try:
                text = page.get_textpage()
                if text.count_chars() <= 20000:
                    yield text.get_text_bounded()[:20000]
                else:
                    yield ""
            finally:
                page.close()


if __name__ == "__main__":
    data = sys.stdin.buffer.read(12_000_000)
    if len(data) < 12_000_000:
        json.dump(list(pages(data)), sys.stdout)
