"""Embed SDL screenshots and tolerance-colored pixel differences in a report."""

import base64
from html import escape
import struct
import zlib


def read_sdl_bmp(path):
    data = path.read_bytes()
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError(f"invalid screenshot: {path}")
    offset = struct.unpack_from("<I", data, 10)[0]
    header, width, height, planes, bits, compression = struct.unpack_from("<IiiHHI", data, 14)
    if header < 40 or width <= 0 or height == 0 or (planes, bits, compression) != (1, 24, 0):
        raise ValueError(f"expected uncompressed 24-bit SDL screenshot: {path}")
    stride = (width * 3 + 3) & ~3
    rows = abs(height)
    if offset < 14 + header or offset + stride * rows > len(data):
        raise ValueError(f"truncated screenshot: {path}")
    rgb = bytearray()
    for row in range(rows):
        position = offset + (rows - 1 - row if height > 0 else row) * stride
        bgr = data[position:position + width * 3]
        line = bytearray(len(bgr))
        line[0::3], line[1::3], line[2::3] = bgr[2::3], bgr[1::3], bgr[0::3]
        rgb.extend(line)
    return width, rows, bytes(rgb)


def difference(baseline, candidate, tolerance):
    width, height, before = baseline
    if candidate[:2] != (width, height):
        raise ValueError("cannot compare screenshots with different dimensions")
    after = candidate[2]
    rgb = bytearray()
    minor = major = 0
    for index in range(0, len(before), 3):
        a, b = before[index:index + 3], after[index:index + 3]
        delta = max(abs(x - y) for x, y in zip(a, b))
        if delta == 0:
            gray = (77 * a[0] + 150 * a[1] + 29 * a[2]) // 256
            rgb.extend((gray, gray, gray))
        elif delta <= tolerance:
            minor += 1
            rgb.extend((42, 114, 231))
        else:
            major += 1
            rgb.extend((226, 45, 52))
    return (width, height, bytes(rgb)), minor, major


def png_data_url(image):
    width, height, rgb = image

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    stride = width * 3
    rows = b"".join(b"\0" + rgb[start:start + stride] for start in range(0, len(rgb), stride))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows))
           + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def image_report(images, labels, tolerance):
    def figure(image, title):
        width, height, _ = image
        return (f'<figure><img src="{png_data_url(image)}" width="{width}" height="{height}" '
                f'alt="{escape(title)}"><figcaption>{escape(title)}</figcaption></figure>')

    frames = "".join(figure(image, f"{label} final frame") for image, label in zip(images, labels))
    legend = ""
    if len(images) == 2:
        diff, minor, major = difference(*images, tolerance)
        frames += figure(diff, "Pixel difference")
        matches = diff[0] * diff[1] - minor - major
        legend = (f"<p>Gray: {matches:,} exact matches. Blue: {minor:,} differences within tolerance. "
                  f"Red: {major:,} differences above tolerance. "
                  f"Tolerance is {tolerance}/255 per RGB channel.</p>")
    return f'<h6>Final rendered frame</h6><div class="frames">{frames}</div>{legend}'
