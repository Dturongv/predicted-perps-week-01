"""Render the original Kestrel mark as an antialiased 256x256 RGB PNG."""
from pathlib import Path
import struct
import zlib

SIZE = 256
SCALE = 4
WIDTH = SIZE * SCALE
NAVY = (15, 31, 43)
PAPER = (241, 244, 237)
MINT = (64, 213, 169)
GOLD = (245, 196, 86)
pixels = bytearray(PAPER * (WIDTH * WIDTH))


def put(x, y, color):
    offset = (y * WIDTH + x) * 3
    pixels[offset:offset + 3] = bytes(color)


def polygon(points, color):
    vertices = [(x * SCALE, y * SCALE) for x, y in points]
    for y in range(max(0, int(min(p[1] for p in vertices))), min(WIDTH, int(max(p[1] for p in vertices)) + 1)):
        intersections = []
        for (x1, y1), (x2, y2) in zip(vertices, vertices[1:] + vertices[:1]):
            if (y1 <= y + 0.5 < y2) or (y2 <= y + 0.5 < y1):
                intersections.append(x1 + (y + 0.5 - y1) * (x2 - x1) / (y2 - y1))
        intersections.sort()
        for left, right in zip(intersections[::2], intersections[1::2]):
            for x in range(max(0, int(left)), min(WIDTH, int(right) + 1)):
                put(x, y, color)


for y in range(WIDTH):
    for x in range(WIDTH):
        dx = max(28 * SCALE - x, 0, x - 228 * SCALE)
        dy = max(28 * SCALE - y, 0, y - 228 * SCALE)
        if dx * dx + dy * dy <= (16 * SCALE) ** 2:
            put(x, y, NAVY)

# A kestrel in flight, its swept wing forming a rising, open silhouette.
polygon([(49, 77), (141, 111), (191, 91), (216, 111), (191, 115), (152, 150), (106, 191), (119, 146)], PAPER)
polygon([(49, 77), (132, 102), (167, 54), (151, 122), (119, 146)], MINT)
polygon([(119, 146), (106, 191), (76, 197), (99, 165)], MINT)
polygon([(190, 104), (195, 107), (190, 110), (186, 107)], GOLD)

rows = bytearray()
for y in range(SIZE):
    rows.append(0)
    for x in range(SIZE):
        for channel in range(3):
            total = sum(pixels[((y * SCALE + dy) * WIDTH + x * SCALE + dx) * 3 + channel] for dy in range(SCALE) for dx in range(SCALE))
            rows.append(total // (SCALE * SCALE))


def chunk(name, data):
    return struct.pack('!I', len(data)) + name + data + struct.pack('!I', zlib.crc32(name + data))


png = b'\x89PNG\r\n\x1a\n'
png += chunk(b'IHDR', struct.pack('!2I5B', SIZE, SIZE, 8, 2, 0, 0, 0))
png += chunk(b'IDAT', zlib.compress(rows, 9))
png += chunk(b'IEND', b'')
destination = Path(__file__).resolve().parents[1] / 'assets' / 'kestrel.png'
destination.parent.mkdir(parents=True, exist_ok=True)
destination.write_bytes(png)
print(f'Wrote {destination.name}: {SIZE}x{SIZE}, {len(png)} bytes')
