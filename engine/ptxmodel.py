"""
ptxmodel: read clip placements, clip gain and clip mutes from a Pro Tools 10+ session (.ptx).

Used by aaf2drt's Pro Tools mode: a Pro Tools AAF carries positions and fades, but not which clips were
muted or their clip gain. Reading the session that the AAF came from fills those in.

Block parsing and decryption are ported from libptformat by Damien Zammit and Robin Gareus
(https://github.com/zamaudio/ptformat). Clip gain (0x2637 dictionary) and the clip mute byte follow the
format notes of pt_api (https://github.com/sebedard-creator/pt_api). This file is therefore licensed
LGPL-2.1-or-later, separately from the MIT-licensed rest of aaf2drt; see THIRD_PARTY_NOTICES.md.
"""
import struct
from pathlib import Path

ZMARK = 0x5A
ZERO_TICKS = 0xE8D4A51000


def _xor_delta(xv, mul, neg):
    for i in range(256):
        if (i * mul) & 0xFF == xv:
            return (-i) & 0xFF if neg else i
    return 0


def _unxor(raw):
    xtype, xval = raw[0x12], raw[0x13]
    if xtype == 0x01:
        d = _xor_delta(xval, 53, False)
    elif xtype == 0x05:
        d = _xor_delta(xval, 11, True)
    else:
        raise ValueError('geen Pro Tools-sessie (onbekend encryptietype)')
    key = bytes((i * d) & 0xFF for i in range(256))
    out = bytearray(raw)
    for i in range(0x14, len(raw)):
        out[i] = raw[i] ^ key[(i & 0xFF) if xtype == 0x01 else ((i >> 12) & 0xFF)]
    return bytes(out)


class _Block:
    __slots__ = ('btype', 'size', 'ctype', 'offset', 'child')


class Session:
    """placements: list of dict(track, channel, k, nch, start, length, gain_db, muted, name), with start/length in
    samples from the session start (the AAF composition start)."""

    def __init__(self, path):
        self.d = _unxor(Path(path).read_bytes())
        self.n = len(self.d)
        self.be = bool(self.d[0x11])
        self.blocks = []
        i = 20
        while i < self.n:
            b = self._block_at(i, None)
            if b:
                self.blocks.append(b)
                i += b.size + 7
            else:
                i += 1
        self.rate = next((self._u(b.offset + 4, 4) for b in self.blocks if b.ctype == 0x1028), None)
        if not self.rate:
            raise ValueError('samplerate van de sessie niet gevonden')
        self._regions()
        self._clip_effects()
        self._tracks()
        self._placements()

    def _u(self, p, n, be=None):
        be = self.be if be is None else be
        return int.from_bytes(self.d[p:p + n], 'big' if be else 'little')

    def _s(self, p):
        ln = self._u(p, 4)
        return self.d[p + 4:p + 4 + ln].decode('utf-8', 'replace')

    def _block_at(self, pos, parent):
        d = self.d
        if pos + 9 > self.n or d[pos] != ZMARK:
            return None
        mx = parent.size + parent.offset if parent else self.n
        b = _Block()
        b.btype = self._u(pos + 1, 2)
        b.size = self._u(pos + 3, 4)
        b.ctype = self._u(pos + 7, 2)
        b.offset = pos + 7
        if b.size + b.offset > mx or (b.btype & 0xFF00):
            return None
        b.child = []
        i = 13 if b.ctype == 0x1004 else 1
        while i < b.size and pos + i < mx:
            c = self._block_at(pos + i, b)
            if c:
                b.child.append(c)
                i += c.size + 7
            else:
                i += 1
        return b

    def _three_point(self, j):
        d = self.d
        if self.be:
            ob, lb, sb = d[j + 4] >> 4, d[j + 3] >> 4, d[j + 2] >> 4
        else:
            ob, lb, sb = d[j + 1] >> 4, d[j + 2] >> 4, d[j + 3] >> 4
        rd = lambda p, k: self._u(p, k, False) if 1 <= k <= 5 else 0
        p = j + 5
        offset = rd(p, ob); p += ob
        length = rd(p, lb)
        return offset, length

    def _regions(self):
        gains = []
        for b in self.blocks:
            if b.ctype == 0x2637:
                raw = self.d[b.offset + 2:b.offset + b.size + 1]
                cnt = struct.unpack_from('<I', raw, 0)[0]
                o = 4
                for _ in range(cnt):
                    if o + 8 > len(raw):
                        break
                    size = struct.unpack_from('<I', raw, o + 4)[0]
                    gains.append(struct.unpack_from('<f', raw, o + 26)[0] if size == 0x16 else None)
                    o += 8 + size
        self.regions = {}
        ridx = 0
        for b in self.blocks:
            if b.ctype not in (0x100B, 0x262A):
                continue
            for c in b.child:
                if c.ctype not in (0x1008, 0x2629) or not c.child:
                    continue
                j = c.offset + 11
                name = self._s(j)
                j += len(name.encode('utf-8', 'replace')) + 4
                off, ln = self._three_point(j)
                gain = 0.0
                k = [x for x in c.child if x.ctype == 0x2628]
                if k:
                    pl = self.d[k[0].offset + 2:k[0].offset + k[0].size + 1]
                    if len(pl) >= 23:
                        gi = struct.unpack_from('<i', pl, len(pl) - 23)[0]
                        if 0 <= gi < len(gains) and gains[gi] is not None:
                            gain = gains[gi]
                self.regions[ridx] = {'name': name, 'offset': off, 'length': ln, 'gain_db': gain}
                ridx += 1

    def _clip_effects(self):
        """Pro Tools Clip Effects (Channel Strip on a clip): one parameter chunk per clip, linked to the clip
        definitions by an 8-byte id stored just before the 'tSkC' tag. Parameters are normalised 0..1 doubles
        ('px' records). Only EQ and filters are converted; frequencies use the 20 Hz - 20 kHz log taper,
        gains are read as +/-18 dB around the centre (close, not exact)."""
        d = self.d
        spans = []
        ridx = 0
        for b in self.blocks:
            if b.ctype not in (0x100B, 0x262A):
                continue
            for c in b.child:
                if c.ctype not in (0x1008, 0x2629) or not c.child:
                    continue
                spans.append((c.offset, c.offset + c.size, ridx))
                ridx += 1
        pos = d.find(b'tSkC')
        while pos != -1:
            q = d.find(b'cfx_param_chnk', pos, pos + 200)
            if q != -1:
                key = d[pos - 9:pos - 1]
                params, m = {}, d.find(b'px\x01\x00', q, q + 4000)
                while m != -1 and m < q + 4000:
                    nl = struct.unpack_from('<I', d, m + 8)[0]
                    if nl > 64:
                        break
                    name = d[m + 12:m + 12 + nl].decode('latin1')
                    params[name] = struct.unpack_from('<d', d, m + 12 + nl)[0]
                    if name == 'Fader Volume On/Off':
                        break
                    m = d.find(b'px\x01\x00', m + 12 + nl + 8, q + 4000)
                eq = _cfx_bands(params)
                if eq:
                    o = d.find(key)
                    while o != -1:
                        if abs(o - pos) > 100:
                            for a, z, r in spans:
                                if a <= o < z:
                                    self.regions[r]['eq'] = eq
                        o = d.find(key, o + 1)
            pos = d.find(b'tSkC', pos + 4)

    def _tracks(self):
        self.chan = {}       # channel index -> (track name, position in track, channel count)
        for b in self.blocks:
            if b.ctype != 0x1015:
                continue
            for c in b.child:
                if c.ctype != 0x1014:
                    continue
                j = c.offset + 2
                name = self._s(j)
                j += len(name.encode('utf-8', 'replace')) + 5
                nch = self._u(j, 4); j += 4
                for k in range(min(nch, 8)):
                    ch = self._u(j, 2); j += 2
                    self.chan.setdefault(ch, (name, k, nch))

    def _placements(self):
        self.placements = []
        d = self.d
        for b in self.blocks:
            if b.ctype != 0x1054:
                continue
            count = 0
            for c in b.child:
                if c.ctype != 0x1052:
                    continue
                for dd in c.child:
                    if dd.ctype != 0x1050 or d[dd.offset + 46] == 0x01:     # 0x01 = fade event
                        continue
                    for e in dd.child:
                        if e.ctype != 0x104F:
                            continue
                        raw = self._u(e.offset + 4, 4) & 0xFFFF
                        start = self._u(e.offset + 9, 5)
                        if start >= ZERO_TICKS:
                            start -= ZERO_TICKS
                        if count in self.chan and raw in self.regions:
                            r = self.regions[raw]
                            name, k, nch = self.chan[count]
                            self.placements.append({'track': name, 'channel': count, 'k': k, 'nch': nch,
                                                    'start': start, 'length': r['length'], 'gain_db': r['gain_db'],
                                                    'muted': d[e.offset + 2] == 0x01, 'name': r['name'],
                                                    'eq': r.get('eq')})
                count += 1

    def lookup(self, track, k, start, end):
        """The placement on this track/channel that overlaps [start, end) (samples) the most, or None."""
        best, ov = None, 0
        for p in self.placements:
            if p['track'] != track or p['k'] != k:
                continue
            o = min(end, p['start'] + p['length']) - max(start, p['start'])
            if o > ov:
                best, ov = p, o
        return best


def _cfx_bands(P):
    """Channel Strip clip parameters -> aaf2drt's 6 Resolve clip-EQ bands, or None when nothing is changed."""
    if not P or P.get('EQ On/Off', 1) < 0.5 and P.get('Filters On/Off', 1) < 0.5:
        return None
    hz = lambda n: 20 * 1000 ** n
    db = lambda n: (n - 0.5) * 36
    on = lambda k: P.get(k, 0) > 0.5
    bands = [{'on': False} for _ in range(6)]
    changed = False
    if P.get('Filters On/Off', 1) > 0.5:
        if on('Filter 1 In/Out'):
            bands[0] = {'on': True, 'freq': hz(P.get('Filter 1 Frequency', 0))}; changed = True
        if on('Filter 2 In/Out'):
            bands[5] = {'on': True, 'freq': hz(P.get('Filter 2 Frequency', 1))}; changed = True
    if P.get('EQ On/Off', 1) > 0.5:
        for i, nm, typ in ((1, 'Low', 0), (2, 'Low-Mid', 1), (3, 'High-Mid', 1), (4, 'High', 0)):
            g = P.get('EQ %s Gain' % nm, 0.5)
            if on('EQ %s In/Out' % nm) and abs(g - 0.5) > 1e-3:
                bands[i] = {'on': True, 'freq': hz(P.get('EQ %s Frequency' % nm, 0.5)), 'gain': round(db(g), 1),
                            'type': typ if i in (1, 4) else 1}
                changed = True
    return bands if changed else None
