"""Zero-dependency QR Code generator (Byte mode, ECC-L, versions 1-10) producing crisp SVG or PNG."""

# Version capacities (data codewords, ec codewords per block, blocks) for ECC Level L
# Only single/two-block versions 1-10 (up to 271 bytes — plenty for URLs + tokens)
_VERSIONS = {
    1:  (19, 7, 1, 0, []),
    2:  (34, 10, 1, 0, [6, 18]),
    3:  (55, 15, 1, 0, [6, 22]),
    4:  (80, 20, 1, 0, [6, 26]),
    5:  (108, 26, 1, 0, [6, 30]),
    6:  (136, 18, 2, 0, [6, 34]),
    7:  (156, 20, 2, 0, [6, 22, 38]),
    8:  (194, 24, 2, 0, [6, 24, 42]),
    9:  (232, 30, 2, 0, [6, 26, 46]),
    10: (274, 18, 2, 2, [6, 28, 50]),  # 2 blocks of 68 + 2 blocks of 69
}

# GF(256) with primitive polynomial 0x11D
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_gen(degree):
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        f = _EXP[i]
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, f)
        poly = nxt
    return poly


def _rs_encode(data, ec_len):
    gen = _rs_gen(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _choose_version(byte_len):
    for ver in range(1, 11):
        total_data, _, _, _, _ = _VERSIONS[ver]
        hdr_bits = 4 + (8 if ver <= 9 else 16)
        if hdr_bits + byte_len * 8 <= total_data * 8:
            return ver
    raise ValueError('QR payload too long (max ~270 bytes)')


def _build_codewords(payload_bytes, ver):
    total_data, ec_per_block, g1_blocks, g2_blocks, _ = _VERSIONS[ver]
    bits = []

    def push(val, n):
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload_bytes), 8 if ver <= 9 else 16)
    for b in payload_bytes:
        push(b, 8)
    cap_bits = total_data * 8
    term = min(4, cap_bits - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    data = []
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i:i + 8]:
            val = (val << 1) | b
        data.append(val)
    pad = (0xEC, 0x11)
    pi = 0
    while len(data) < total_data:
        data.append(pad[pi & 1])
        pi += 1

    # Split into RS blocks
    total_blocks = g1_blocks + g2_blocks
    short_len = total_data // total_blocks
    blocks = []
    ec_blocks = []
    pos = 0
    for b_idx in range(total_blocks):
        blen = short_len if b_idx < g1_blocks else short_len + 1
        blk = data[pos:pos + blen]
        pos += blen
        blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per_block))

    out = []
    max_d = max(len(b) for b in blocks)
    for i in range(max_d):
        for b in blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(ec_per_block):
        for eb in ec_blocks:
            out.append(eb[i])
    return out


def _format_bits(mask_id):
    # ECC Level L = 01
    data = (0b01 << 3) | mask_id
    d = data << 10
    gen = 0b10100110111
    for i in range(14, 9, -1):
        if (d >> i) & 1:
            d ^= gen << (i - 10)
    return ((data << 10) | d) ^ 0b101010000010010


def _version_bits(ver):
    d = ver << 12
    gen = 0b1111100100101
    for i in range(17, 11, -1):
        if (d >> i) & 1:
            d ^= gen << (i - 12)
    return (ver << 12) | d


def make_matrix(text):
    raw = text.encode('utf-8')
    ver = _choose_version(len(raw))
    size = 17 + 4 * ver
    grid = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_fn(r, c, val):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = bool(val)
            reserved[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_fn(r, c, in_outer and (on_border or in_center))

    # Alignment patterns
    align = _VERSIONS[ver][4]
    for r in align:
        for c in align:
            if reserved[r][c]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_fn(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)

    # Timing patterns
    for i in range(8, size - 8):
        if not reserved[6][i]:
            set_fn(6, i, i % 2 == 0)
        if not reserved[i][6]:
            set_fn(i, 6, i % 2 == 0)

    # Dark module & format info placeholders
    set_fn(4 * ver + 9, 8, True)
    for i in range(9):
        if not reserved[8][i]:
            reserved[8][i] = True
        if not reserved[i][8]:
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version info for v7+
    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    # Place data bits
    codewords = _build_codewords(raw, ver)
    bits = []
    for cw in codewords:
        for i in range(7, -1, -1):
            bits.append((cw >> i) & 1)

    bi = 0
    col = size - 1
    up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    grid[r][c] = bool(bits[bi]) if bi < len(bits) else False
                    bi += 1
        up = not up
        col -= 2

    # Evaluate all 8 QR masks and pick the lowest-penalty mask for maximum camera readability
    mask_fns = (
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2 + (r * c) % 3) % 2) == 0,
        lambda r, c: (((r + c) % 2 + (r * c) % 3) % 2) == 0,
    )

    def penalty(m):
        score = 0
        dark_total = 0
        for r in range(size):
            run = 1
            for c in range(1, size):
                if m[r][c] == m[r][c - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
            dark_total += sum(1 for v in m[r] if v)
        for c in range(size):
            run = 1
            for r in range(1, size):
                if m[r][c] == m[r - 1][c]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                v = m[r][c]
                if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                    score += 3
        pct = abs((dark_total * 100) / (size * size) - 50)
        score += int(pct // 5) * 10
        return score

    best_grid = None
    best_score = 10 ** 9
    for mask_id, fn in enumerate(mask_fns):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and fn(r, c):
                    cand[r][c] = not cand[r][c]
        fbits = _format_bits(mask_id)
        for i in range(6):
            cand[8][i] = bool((fbits >> (14 - i)) & 1)
        cand[8][7] = bool((fbits >> 8) & 1)
        cand[8][8] = bool((fbits >> 7) & 1)
        cand[7][8] = bool((fbits >> 6) & 1)
        for i in range(6):
            cand[5 - i][8] = bool((fbits >> (5 - i)) & 1)
        for i in range(8):
            cand[8][size - 1 - i] = bool((fbits >> i) & 1)
        for i in range(7):
            cand[size - 1 - i][8] = bool((fbits >> (14 - i)) & 1)
        sc = penalty(cand)
        if sc < best_score:
            best_score = sc
            best_grid = cand
    return best_grid


def to_svg(text, box_px=6, border=4):
    mat = make_matrix(text)
    n = len(mat)
    dim = (n + 2 * border) * box_px
    rects = []
    for r, row in enumerate(mat):
        for c, dark in enumerate(row):
            if dark:
                x = (c + border) * box_px
                y = (r + border) * box_px
                rects.append(f'<rect x="{x}" y="{y}" width="{box_px}" height="{box_px}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{dim}" height="{dim}">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#0e0b16">{"".join(rects)}</g></svg>'
    )
