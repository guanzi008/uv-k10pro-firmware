"""Repeatable synthetic levels for comparing both LCD implementations."""

from PIL import Image, ImageOps

START_HZ = 145100000
STEP_HZ = 12500
BINS = 128
STRONG_BIN = 55
# Offsets recorded in the project's CHI 8.01.49 NOR backup.
BAND_OFFSETS = (172, 175, 175, 170, 175, 172, 160)


def level(bin_index, sweep=0):
    if not 0 <= bin_index < BINS:
        return 70
    noise = 68 + ((bin_index * 29 + bin_index * bin_index * 7 + sweep * 3) % 9)
    carriers = (
        (15, 30, 12),
        (32, 19, 8),
        (STRONG_BIN, 71 - 5 * (sweep % 3), 15),
        (73, 23, 17),
        (96, 41, 7),
        (111, 34 if sweep % 6 < 3 else 0, 10),
    )
    extra = max(0, *(height - abs(bin_index - center) * taper for center, height, taper in carriers))
    return noise + extra


def lcd_preview(buffer, scale=4):
    """One LCD bit per pixel. Colors illustrate a single backlight setting."""
    image = Image.new("L", (128, 64))
    image.putdata([
        255 if buffer[y // 8 * 128 + x] & (1 << (y % 8)) else 0
        for y in range(64) for x in range(128)
    ])
    return ImageOps.colorize(image, "#ead5a5", "#252a24").resize((128 * scale, 64 * scale), Image.Resampling.NEAREST)
