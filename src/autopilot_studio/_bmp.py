"""Decode bounded Windows BMP templates into top-down BGRA8."""

from collections.abc import Callable
from struct import unpack_from

from .contracts import ErrorCode

MAX_PIXELS = 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024


class BitmapError(ValueError):
    def __init__(self, message: str, code: ErrorCode = ErrorCode.INVALID_REQUEST) -> None:
        super().__init__(message)
        self.code = code


def decode_bmp(data: bytes, check: Callable[[], None]) -> tuple[int, int, bytes]:
    if not 54 <= len(data) <= MAX_FILE_BYTES or data[:2] != b"BM":
        raise BitmapError("Invalid BMP header or file size")
    file_size, pixel_offset = unpack_from("<IxxxxI", data, 2)
    header, width, signed_height, planes, depth, compression = unpack_from("<IiiHHI", data, 14)
    if header not in (40, 52, 56, 108, 124) or compression not in (0, 3, 6):
        raise BitmapError("Unsupported BMP header or compression", ErrorCode.UNSUPPORTED)
    height = abs(signed_height)
    if planes != 1 or width <= 0 or height == 0 or width * height > MAX_PIXELS:
        raise BitmapError("Invalid BMP dimensions or plane count")
    if depth not in (1, 4, 8, 16, 24, 32) or (compression and depth not in (16, 32)):
        raise BitmapError("Unsupported BMP color format", ErrorCode.UNSUPPORTED)
    row_size = (width * depth + 31) // 32 * 4
    header_end = 14 + header
    end = pixel_offset + row_size * height
    if (
        header_end > pixel_offset
        or end > len(data)
        or (file_size and not end <= file_size <= len(data))
    ):
        raise BitmapError("Truncated BMP header or pixel data")

    palette: tuple[bytes, ...] = ()
    masks: tuple[tuple[int, int, int], ...] = ()
    if depth <= 8:
        count = unpack_from("<I", data, 46)[0] or 1 << depth
        if count > 1 << depth or header_end + 4 * count > pixel_offset:
            raise BitmapError("Invalid BMP palette")
        palette = tuple(
            data[i : i + 3] + b"\xff" for i in range(header_end, header_end + 4 * count, 4)
        )
    elif compression:
        count = 4 if compression == 6 or header >= 56 else 3
        if 54 + 4 * count > pixel_offset or (compression == 6 and header == 52):
            raise BitmapError("Truncated BMP bit masks")
        rgb = unpack_from(f"<{count}I", data, 54)
        if compression == 6 and not rgb[3]:
            raise BitmapError("Missing BMP alpha mask")
        masks = _channels((rgb[2], rgb[1], rgb[0], rgb[3] if count == 4 else 0), depth)
    elif depth == 16:
        masks = _channels((0x1F, 0x3E0, 0x7C00, 0), depth)

    bgra = bytearray(width * height * 4)
    opaque = b"\xff" * width if depth in (24, 32) and not masks else b""
    for y in range(height):
        check()
        stored_y = height - y - 1 if signed_height > 0 else y
        row = pixel_offset + stored_y * row_size
        if opaque:
            step = depth // 8
            start = y * width * 4
            for channel in range(3):
                bgra[start + channel : start + width * 4 : 4] = data[
                    row + channel : row + width * step : step
                ]
            bgra[start + 3 : start + width * 4 : 4] = opaque
            continue
        for x in range(width):
            if x and x % 1024 == 0:
                check()
            if palette:
                bit = x * depth
                index = data[row + bit // 8] >> (8 - depth - bit % 8) & ((1 << depth) - 1)
                if index >= len(palette):
                    raise BitmapError("BMP pixel index is outside the palette")
                pixel = palette[index]
            else:
                start = row + x * (depth // 8)
                value = int.from_bytes(data[start : start + depth // 8], "little")
                pixel = bytes(
                    ((value & mask) >> shift) * 255 // maximum if mask else 255
                    for mask, shift, maximum in masks
                )
            target = (y * width + x) * 4
            bgra[target : target + 4] = pixel
    return width, height, bytes(bgra)


def _channels(masks: tuple[int, ...], depth: int) -> tuple[tuple[int, int, int], ...]:
    used = 0
    channels = []
    for index, mask in enumerate(masks):
        if mask == 0 and index == 3:
            channels.append((0, 0, 0))
            continue
        if mask == 0 or mask >> depth or used & mask:
            raise BitmapError("Invalid or overlapping BMP bit masks")
        shift = (mask & -mask).bit_length() - 1
        maximum = mask >> shift
        if maximum & (maximum + 1):
            raise BitmapError("BMP bit mask must be contiguous")
        channels.append((mask, shift, maximum))
        used |= mask
    return tuple(channels)
