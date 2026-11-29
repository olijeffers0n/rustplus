"""
Decoding for version 1 camera ray ("lidar") packets.

Version 1 packets come in two flavours, selected by ``AppCameraRays.sample_count``:

* ``sample_count == 0`` - the legacy lookback stream. Samples land on the seeded shuffle of the
  pixel grid (see ``generate_shuffled_positions``) starting at ``sample_offset``.
* ``sample_count > 0`` - the packed stream. If the first byte is ``1`` it is raw 3-byte samples,
  otherwise it is an adaptive binary range coder (LZMA style) where every sample is predicted from
  its left / upper neighbours. Samples land on a 4x5 tiled ordering of the pixel grid
  (see ``generate_tiled_positions``) starting at ``sample_offset``.

Every sample is a ``(distance, alignment, material)`` triple:
distance is 10 bits (0..1023), alignment 6 bits (0..63), material 8 bits.
"""

from typing import List, Tuple

MAX_DISTANCE = 1023
SKY_DISTANCE = MAX_DISTANCE

# Position of each of the 20 passes inside a 4 wide x 5 tall tile
TILE_X = (0, 2, 2, 0, 1, 3, 1, 3, 1, 3, 0, 2, 1, 3, 0, 2, 0, 1, 2, 3)
TILE_Y = (0, 2, 0, 2, 1, 1, 3, 3, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 4, 4)
TILE_PASSES = 20

# Probability model size. The client allocates 7593 entries; a little slack avoids IndexError
# on corrupt data (which decodes to garbage either way).
PROBABILITY_COUNT = 8192
PROBABILITY_INIT = 2048

_UINT32 = 0xFFFFFFFF
_TOP = 1 << 24


def tiles_across(width: int) -> int:
    return -(-width // 4)


def tile_count(width: int, height: int) -> int:
    return tiles_across(width) * -(-height // 5)


def generate_tiled_positions(width: int, height: int) -> List[int]:
    """
    Flat [x0, y0, x1, y1, ...] list of the pixel each packed sample index maps to.
    Positions that fall outside the image (partial tiles) are -1.
    """
    across = tiles_across(width)
    tiles = tile_count(width, height)
    positions = [0] * (TILE_PASSES * tiles * 2)

    index = 0
    for tile_pass in range(TILE_PASSES):
        for tile in range(tiles):
            x = (tile % across) * 4 + TILE_X[tile_pass]
            y = 5 * (tile // across) + TILE_Y[tile_pass]
            outside = x >= width or y >= height
            positions[index] = -1 if outside else x
            positions[index + 1] = -1 if outside else y
            index += 2

    return positions


def sample_jitter(position: int, seed: int, amount: float) -> Tuple[float, float]:
    """Per sample sub-pixel jitter, in sample-grid units."""
    a = ((position * 2654435761) & _UINT32) ^ (seed & _UINT32)
    a ^= a >> 16
    a = (a * 2246822507) & _UINT32
    a ^= a >> 13
    a = (a * 3266489909) & _UINT32
    a ^= a >> 16

    return (
        2 * ((a & 0xFFFF) / 65536 - 0.5) * amount,
        2 * ((a >> 16) / 65536 - 0.5) * amount,
    )


def _distance_bucket(value: int) -> int:
    if value <= 2:
        return value
    if value <= 4:
        return 3
    if value <= 8:
        return 4
    if value <= 16:
        return 5
    if value <= 64:
        return 6
    return 7


class _RangeDecoder:
    __slots__ = ("data", "pointer", "range", "code", "probs")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pointer = 0
        self.range = _UINT32
        self.code = 0
        self.probs = [PROBABILITY_INIT] * PROBABILITY_COUNT

        for _ in range(5):
            self.code = ((self.code << 8) | self._byte()) & _UINT32

    def _byte(self) -> int:
        if self.pointer < len(self.data):
            value = self.data[self.pointer]
            self.pointer += 1
            return value
        return 0

    def _normalise(self) -> None:
        while self.range < _TOP:
            self.range = (self.range << 8) & _UINT32
            self.code = ((self.code << 8) | self._byte()) & _UINT32

    def bit(self, context: int) -> int:
        probs = self.probs
        prob = probs[context]
        bound = (self.range >> 12) * prob

        if self.code < bound:
            self.range = bound
            probs[context] = prob + ((4096 - prob) >> 4)
            result = 0
        else:
            self.code -= bound
            self.range -= bound
            probs[context] = prob - (prob >> 4)
            result = 1

        if self.range < _TOP:
            self._normalise()

        return result

    def direct_bits(self, count: int) -> int:
        result = 0
        for _ in range(count):
            self.range >>= 1
            value = 0
            if self.code >= self.range:
                self.code -= self.range
                value = 1
            if self.range < _TOP:
                self._normalise()
            result = (result << 1) | value
        return result

    def bit_tree(self, context: int, bits: int) -> int:
        node = 1
        for _ in range(bits):
            node = (node << 1) | self.bit(context + node)
        return node - (1 << bits)

    def exp_golomb(self, context: int) -> int:
        prefix = 0
        while self.bit(context + min(prefix, 15)):
            prefix += 1

        base = context + 16 + 4 * min(prefix, 15)
        value = 1
        for i in range(prefix):
            if i == 0:
                bit = self.bit(base)
            elif i == 1:
                bit = self.bit(base + 1 + (value & 1))
            else:
                bit = self.direct_bits(1)
            value = (value << 1) | bit

        return value - 1


def decode_packed(
    data: bytes, sample_count: int, sample_offset: int, width: int, height: int
) -> Tuple[List[int], List[int], List[int]]:
    """
    Decodes a packed ray stream into (distance, alignment, material) lists of ``sample_count``.
    """
    distance = [0] * sample_count
    alignment = [0] * sample_count
    material = [0] * sample_count

    if len(data) > 0 and data[0] == 1:
        for n in range(sample_count):
            base = 1 + 3 * n
            hi = data[base] if base < len(data) else 0
            lo = data[base + 1] if base + 1 < len(data) else 0
            distance[n] = (hi << 2) | (lo >> 6)
            alignment[n] = lo & 63
            material[n] = data[base + 2] if base + 2 < len(data) else 0
        return distance, alignment, material

    decoder = _RangeDecoder(data)
    bit = decoder.bit

    across = tiles_across(width)
    tiles = tile_count(width, height)
    stream_length = TILE_PASSES * tiles

    def material_class(index: int) -> int:
        mat = material[index]
        if distance[index] == SKY_DISTANCE and alignment[index] == 0 and mat == 0:
            return 8
        return mat if mat < 8 else 9

    for e in range(sample_count):
        position = sample_offset + e
        while position >= stream_length:
            position -= stream_length

        tile = position % tiles
        column = tile % across

        left = e - 1 if e >= 1 and column > 0 else -1
        up = e - across if e >= across and tile >= across else -1
        up_left = up - 1 if up >= 0 and column > 0 else -1

        p = 2 if left >= 0 else 3
        left_class = material_class(left) if left >= 0 else 10
        up_class = material_class(up) if up >= 0 else 10
        y = 11 * left_class + up_class

        if left >= 0:
            same = (
                1
                if up >= 0
                and distance[left] == distance[up]
                and alignment[left] == alignment[up]
                and material[left] == material[up]
                else 0
            )
            if bit(2 * y + same):
                distance[e] = distance[left]
                alignment[e] = alignment[left]
                material[e] = material[left]
                continue
            if up >= 0 and not same and bit(242 + y):
                distance[e] = distance[up]
                alignment[e] = alignment[up]
                material[e] = material[up]
                continue

        w = decoder.bit_tree(363 + 16 * y, 4)

        if w == 9:
            distance[e] = decoder.direct_bits(10)
            alignment[e] = decoder.direct_bits(6)
            material[e] = decoder.direct_bits(8)
            continue

        if w == 8:
            distance[e] = SKY_DISTANCE
            alignment[e] = 0
            material[e] = 0
            continue

        x_match = left >= 0 and left_class == w
        b_match = up >= 0 and up_class == w
        m_match = up_left >= 0 and material_class(up_left) == w

        if x_match and b_match:
            d_left = distance[left]
            d_up = distance[up]
            if m_match:
                d_corner = distance[up_left]
                hi = max(d_left, d_up)
                lo = min(d_left, d_up)
                predicted = (
                    lo if d_corner >= hi else hi if d_corner <= lo else d_left + d_up - d_corner
                )
            else:
                predicted = (d_left + d_up) >> 1
            ctx = _distance_bucket(abs(d_left - d_up))
        elif x_match:
            predicted = distance[left]
            ctx = 7 if p == 3 else min(7, 1 + p)
        elif b_match:
            predicted = distance[up]
            ctx = min(7, 1 + p)
        else:
            predicted = -1
            ctx = 0

        if predicted >= 0:
            delta = 0
            if bit(2299 + 4 * (8 * w + ctx) + p):
                negative = bit(2619 + 8 * w + ctx)
                magnitude = decoder.exp_golomb(2699 + 80 * (4 * ctx + p)) + 1
                delta = -magnitude if negative else magnitude
            k = predicted + delta
        else:
            k = decoder.exp_golomb(5259 + 80 * w)

        if x_match or b_match:
            if x_match and b_match:
                base_alignment = (alignment[left] + alignment[up] + 1) >> 1
            else:
                base_alignment = alignment[left if x_match else up]
            delta = 0
            if bit(6059 + 2 * w + (1 if k == predicted else 0)):
                negative = bit(6079 + w)
                magnitude = decoder.exp_golomb(6089 + 80 * w) + 1
                delta = -magnitude if negative else magnitude
            r = base_alignment + delta
        else:
            r = decoder.bit_tree(6889 + 64 * w, 6)

        # The client stores into Uint16 / Uint8 arrays, so mirror the wrap-around
        distance[e] = k & 0xFFFF
        alignment[e] = r & 0xFF
        material[e] = w & 0xFF

    return distance, alignment, material


def decode_legacy(data: bytes) -> List[Tuple[int, int, int]]:
    """Decodes the legacy lookback ray stream into raw (distance, alignment, material) triples."""
    lookback = [[0, 0, 0] for _ in range(64)]
    rays = []
    pointer = 0
    length = len(data)

    def store(t: int, r: int, i: int) -> None:
        slot = lookback[(3 * (t // 128) + 5 * (r // 16) + 7 * i) & 63]
        slot[0], slot[1], slot[2] = t, r, i

    try:
        while pointer < length:
            byte = data[pointer]
            pointer += 1

            if byte == 255:
                hi, lo, i = data[pointer], data[pointer + 1], data[pointer + 2]
                pointer += 3
                t = (hi << 2) | (lo >> 6)
                r = lo & 63
                store(t, r, i)
            else:
                mode = byte & 192
                previous = lookback[byte & 63]

                if mode == 0:
                    t, r, i = previous
                elif mode == 64:
                    packed = data[pointer]
                    pointer += 1
                    t = previous[0] + ((packed >> 3) - 15)
                    r = previous[1] + ((packed & 7) - 3)
                    i = previous[2]
                elif mode == 128:
                    t = previous[0] + (data[pointer] - 127)
                    pointer += 1
                    r = previous[1]
                    i = previous[2]
                else:
                    hi, lo = data[pointer], data[pointer + 1]
                    pointer += 2
                    t = (hi << 2) | (lo >> 6)
                    r = lo & 63
                    i = byte & 63
                    store(t, r, i)

            rays.append((t, r, i))
    except IndexError:
        # Truncated final ray
        pass

    return rays
