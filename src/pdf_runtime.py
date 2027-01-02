"""Small helpers for optional PDF runtime dependencies."""

PYMUPDF_INSTALL_HINT = (
    "It is not installed by default because of its licence (AGPL-3.0). An administrator can "
    "install `pymupdf` in Cookbook > Dependencies and then restart Odysseus. "
    "Without Docker, `pip install -r requirements-optional.txt` works too."
)
PDF_VIEWER_PYMUPDF_MISSING = f"The PDF viewer needs PyMuPDF. {PYMUPDF_INSTALL_HINT}"


def load_pymupdf_for_pdf_viewer():
    """Return the PyMuPDF module, or raise a user-facing setup hint."""
    try:
        import fitz  # PyMuPDF, optional
    except ImportError as exc:
        raise RuntimeError(PDF_VIEWER_PYMUPDF_MISSING) from exc
    return fitz
