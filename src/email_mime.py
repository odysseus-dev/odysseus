"""Shared MIME text decoding for the web email helpers and MCP server."""
import email.utils


def decode_text_part(part) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, ValueError):
        # Broken senders can label valid UTF-8 with an unsupported codec.
        return payload.decode("utf-8", errors="replace")


def decode_address_header(raw, decode) -> str:
    """Decode the names in a From, To or Cc header and keep the addresses readable.

    "=?utf-8?q?M=C3=BCller=2C_Jan?= <jan@example.com>" is one person. Its plain
    decoded form "Müller, Jan <jan@example.com>" reads as two, so quote the names.
    """
    text = decode(raw)
    people = email.utils.getaddresses([str(raw or "")])
    addresses = [address for _, address in people]
    if not any(addresses) or addresses == [address for _, address in email.utils.getaddresses([text])]:
        return text
    return ", ".join(
        f'"{email.utils.quote(decode(name))}" <{address}>' if name else address
        for name, address in people if address
    )
