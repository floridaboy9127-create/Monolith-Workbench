"""Bounded presentation input and render results for the contained Qt worker."""

from monolith_core import theme
from monolith_core.worker_protocol import FRAME_HEADER, decode_frame, encode_frame
from monolith_core.protected_project import MAX_BASE_BYTES, MAX_EDIT_FIELDS, is_edit_field

MAX_DIMENSION = 1800
MAX_PAGES = 250
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_RASTER_REPLY = MAX_DIMENSION ** 2 * 4 + 4096
MAX_SOURCE_REPLY = MAX_TEXT_BYTES + FRAME_HEADER.size
MAX_BUNDLE_BYTES = 32 * 1024 * 1024
MAX_BUNDLE_REPLY = MAX_BUNDLE_BYTES + 4096
MAX_NATIVE_REPLY = MAX_BASE_BYTES + 4096


def capture_canvas_theme():
    return [theme.active_studio(), theme.active_accent_name(), theme.active_canvas_mode(),
            *theme.active_accessibility()]


def decode_canvas_theme(value):
    if not isinstance(value, list) or len(value) != 6:
        raise ValueError("Invalid shared canvas theme.")
    studio, accent, canvas, contrast, brightness, high_contrast = value
    if (not all(isinstance(name, str) for name in (studio, accent, canvas))
            or studio not in theme.STUDIO_STRUCTURES or (accent and accent not in theme.THEMES)
            or canvas not in theme.CANVAS_MODES or type(high_contrast) is not bool
            or type(contrast) not in (int, float) or not theme.CONTRAST_MIN <= contrast <= theme.CONTRAST_MAX
            or type(brightness) not in (int, float) or not theme.BRIGHTNESS_MIN <= brightness <= theme.BRIGHTNESS_MAX):
        raise ValueError("Invalid shared canvas theme.")
    return studio, accent, canvas, contrast, brightness, high_contrast


def encode(header, pixels=b""):
    return encode_frame(header) + pixels


def decode(reply, mode, page):
    if len(reply) < FRAME_HEADER.size:
        raise ValueError("The preview worker returned an incomplete reply.")
    size = FRAME_HEADER.unpack_from(reply)[0]
    limit = MAX_TEXT_BYTES if mode in ("source", "edit_fields") else 2048
    end = FRAME_HEADER.size + size
    if size > limit or end > len(reply):
        raise ValueError("The preview worker returned invalid metadata.")
    header = decode_frame(reply[:end], limit)
    if header.get("mode") != mode or type(header.get("page")) is not int or header["page"] != page:
        raise ValueError("The preview worker returned a reply for a different page.")
    body = reply[end:]
    if mode == "native_revision":
        if set(header) != {"mode", "page"} or not 0 < len(body) <= MAX_BASE_BYTES:
            raise ValueError("The worker returned an invalid native revision.")
        return body
    if mode in ("bundle", "export_pdf"):
        if set(header) != {"mode", "page"} or not 0 < len(body) <= MAX_BUNDLE_BYTES:
            raise ValueError("The preview worker returned an invalid export.")
        if mode == "export_pdf" and not body.startswith(b"%PDF-"):
            raise ValueError("The preview worker returned an invalid PDF export.")
        return body
    if mode == "edit_fields":
        if set(header) != {"mode", "page", "fields"} or body:
            raise ValueError("The preview worker returned unexpected editable data.")
        return _edit_fields(header["fields"])
    if mode == "source":
        if set(header) != {"mode", "page", "lines"} or body:
            raise ValueError("The preview worker returned unexpected source data.")
        return _source_rows(header["lines"])
    if set(header) != {"mode", "page", "pages", "width", "height", "warning"}:
        raise ValueError("The preview worker returned unexpected image data.")
    count, width, height = (header[name] for name in ("pages", "width", "height"))
    warning = header["warning"]
    if (any(type(x) is not int for x in (count, width, height)) or not 1 <= count <= MAX_PAGES
            or not isinstance(warning, str) or len(warning) > 256):
        raise ValueError("The preview worker returned invalid image dimensions.")
    if page >= count:
        if width or height or body:
            raise ValueError("The preview worker returned pixels for a missing page.")
        return count, 0, 0, b"", warning
    if not (1 <= width <= MAX_DIMENSION and 1 <= height <= MAX_DIMENSION and len(body) == width * height * 4):
        raise ValueError("The preview worker returned an invalid pixel buffer.")
    return count, width, height, body, warning


def _source_rows(raw):
    if not isinstance(raw, list) or len(raw) > 20_000:
        raise ValueError("The preview worker returned too many source rows.")
    rows = []
    runs = 0
    for line in raw:
        if not isinstance(line, list) or not line:
            raise ValueError("The preview worker returned an invalid source row.")
        runs += len(line)
        if runs > 80_000:
            raise ValueError("The preview worker returned too many source runs.")
        row = []
        for part in line:
            if not isinstance(part, list) or len(part) != 2 or not isinstance(part[0], str):
                raise ValueError("The preview worker returned an invalid source run.")
            text, style = part
            if (isinstance(style, list) and len(style) == 3 and style[0] == "break"
                    and all(isinstance(x, str) for x in style)):
                style = tuple(style)
            if not isinstance(style, (str, tuple)):
                raise ValueError("The preview worker returned an invalid source style.")
            row.append((text, style))
        rows.append(tuple(row))
    return rows


def _edit_fields(raw):
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_EDIT_FIELDS:
        raise ValueError("The preview worker returned an invalid editable section count.")
    seen = set()
    for field in raw:
        if (not isinstance(field, dict) or set(field) != {"id", "kind", "page", "text"}
                or not is_edit_field(field["id"]) or field["id"] in seen
                or field["kind"] not in ("text", "latex") or type(field["page"]) is not int
                or not 1 <= field["page"] <= MAX_PAGES or not isinstance(field["text"], str)
                or "\x00" in field["text"]):
            raise ValueError("The preview worker returned an invalid editable section.")
        field["text"].encode("utf-8", errors="strict")
        seen.add(field["id"])
    return raw
