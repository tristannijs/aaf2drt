"""Link to: find the original source files (camera files, recorder WAVs) for the clips of an AAF.

The user points at one or more folders; every folder is searched recursively. Audio files are indexed by
reading their BWF/iXML headers (start time, length, channels, track names). Video files are only probed with
ffprobe when their name matches, or, as a last resort, when no name matched at all.

A clip is linked to a file when the name matches (exactly after normalising, or one name contains the other)
and the file's timecode range covers the part of the source the clip uses. Without a name match, a file whose
timecode range covers the clip is accepted when it is the only one (with the same channel count for audio).
"""
import os, re, struct

AUDIO_EXT = ('.wav', '.bwf', '.wave')        # other audio (mp3, aif, ...): the Avid media are used
VIDEO_EXT = ('.mov', '.mp4', '.mxf', '.mkv', '.avi', '.mts', '.m2ts', '.mpg', '.mpeg', '.m4v', '.braw', '.r3d',
             '.ari', '.crm', '.dng', '.mpg4')
TOL = 0.05            # seconds of slack on timecode comparisons (about a frame)


def norm(s):
    s = str(s or '')
    if s.startswith(('/', 'file:')) or '\\' in s:          # a path: only the file name counts
        s = s.replace('\\', '/').rsplit('/', 1)[-1]
    s = re.sub(r'\.(wav|bwf|wave|mov|mp4|mxf|mkv|avi|mts|m2ts|braw|r3d|ari|crm|m4v)$', '', s, flags=re.I)
    return re.sub(r'[^0-9a-z]+', '', s.lower())


def read_wav_header(path):
    """BWF/iXML header of a WAV: dict(nch, sr, bits, frames, start (s), names, scene, take, tape) or None."""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(12)
            if len(head) < 12 or head[8:12] != b'WAVE' or head[:4] not in (b'RIFF', b'RF64'):
                return None
            info = {'names': [], 'start': 0.0}
            ds64 = None
            data_size = None
            while True:
                ch = fh.read(8)
                if len(ch) < 8:
                    break
                cid, size = ch[:4], struct.unpack('<I', ch[4:])[0]
                if cid == b'data':
                    data_size = ds64 if (size == 0xFFFFFFFF and ds64) else size
                    break
                body = fh.read(size + (size & 1)) if size < 4 << 20 else None
                if body is None:
                    fh.seek(size + (size & 1), 1)
                    continue
                if cid == b'ds64' and len(body) >= 24:
                    ds64 = struct.unpack_from('<Q', body, 8)[0]
                elif cid == b'fmt ' and len(body) >= 16:
                    _, nch, sr, _, _, bits = struct.unpack_from('<HHIIHH', body, 0)
                    info.update(nch=nch, sr=sr, bits=bits)
                elif cid == b'bext' and len(body) >= 346:
                    lo, hi = struct.unpack_from('<II', body, 338)
                    info['timeref'] = lo + (hi << 32)
                elif cid == b'iXML':
                    x = body.decode('utf-8', errors='replace')
                    tracks = re.findall(r'<TRACK>(.*?)</TRACK>', x, re.S)
                    named = []
                    for t in tracks:
                        idx = re.search(r'<INTERLEAVE_INDEX>(\d+)</INTERLEAVE_INDEX>', t) or \
                            re.search(r'<CHANNEL_INDEX>(\d+)</CHANNEL_INDEX>', t)
                        nm = re.search(r'<NAME>(.*?)</NAME>', t, re.S)
                        named.append((int(idx.group(1)) if idx else len(named) + 1, (nm.group(1).strip() if nm else '')))
                    info['names'] = [n for _, n in sorted(named)]
                    for k in ('SCENE', 'TAKE', 'TAPE'):
                        m = re.search(r'<%s>(.*?)</%s>' % (k, k), x, re.S)
                        if m:
                            info[k.lower()] = m.group(1).strip()
            if 'sr' not in info or not data_size:
                return None
            info['frames'] = data_size // max(1, info['nch'] * info['bits'] // 8)
            info['start'] = info.get('timeref', 0) / float(info['sr'])
            info['dur'] = info['frames'] / float(info['sr'])
            return info
    except (OSError, struct.error):
        return None


class SourceIndex:
    def __init__(self, dirs, probe_video, local=lambda p: p, log=lambda *a: None):
        """dirs: folders to search (recursively). probe_video(path) -> dict(tc, fps, frames, ...)."""
        self.audio, self.video = [], []
        self.probe_video, self.log = probe_video, log
        self._vprobe = {}
        for d in dirs:
            d = local(d)
            for root, subs, files in os.walk(d):
                subs[:] = [s for s in subs if not s.startswith('.')]
                for f in files:
                    if f.startswith('._') or f.startswith('.'):
                        continue
                    p = os.path.join(root, f)
                    ext = os.path.splitext(f)[1].lower()
                    if ext in AUDIO_EXT:
                        h = read_wav_header(p)
                        if h:
                            self.audio.append(dict(h, path=p, key=norm(f)))
                    elif ext in VIDEO_EXT:
                        self.video.append({'path': p, 'key': norm(f)})
        log('Bronmappen: %d audio- en %d videobestanden gevonden' % (len(self.audio), len(self.video)))

    @staticmethod
    def _name_hits(entries, names):
        keys = [k for k in (norm(n) for n in names if n) if len(k) >= 3]
        exact = [e for e in entries if e['key'] in keys]
        if exact:
            return exact, 'naam'
        part = [e for e in entries if len(e['key']) >= 6 and any(e['key'] in k or (len(k) >= 6 and k in e['key'])
                                                                    for k in keys)]
        return part, 'naam'

    def find_audio(self, names, pos, dur, nch=None):
        """Original WAV for a stretch [pos, pos + dur] (seconds on the recorder timecode) of a source known by
        names. Returns (entry, how) or (None, reason)."""
        covers = lambda e: e['start'] - TOL <= pos and pos + dur <= e['start'] + e['dur'] + TOL
        hits, how = self._name_hits(self.audio, names)
        good = [e for e in hits if covers(e)]
        if len(good) > 1 and nch:
            good = [e for e in good if e['nch'] == nch] or good
        if good:
            return min(good, key=lambda e: len(e['key'])), how
        tc = [e for e in self.audio if covers(e) and (nch is None or e['nch'] == nch)]
        if len(tc) == 1:
            return tc[0], 'timecode'
        if len(tc) > 1:
            return None, '%d bestanden met dezelfde timecode, geen naam die past' % len(tc)
        return None, ('naam gevonden maar timecode past niet' if hits else 'niet gevonden')

    def _probe(self, e):
        if e['path'] not in self._vprobe:
            try:
                self._vprobe[e['path']] = self.probe_video(e['path'])
            except Exception:
                self._vprobe[e['path']] = None
        return self._vprobe[e['path']]

    def find_video(self, names, pos, dur, tc_seconds):
        """Original video for a stretch [pos, pos + dur] (seconds on the source timecode).
        tc_seconds(info) -> start of a probed file in seconds, or None when it has no usable timecode."""
        def covers(e):
            info = self._probe(e)
            if not info:
                return False
            s = tc_seconds(info)
            if s is None:
                return None                     # no timecode: trust the name
            d = (info.get('frames') or 0) / float(info.get('fps') or 25)
            return s - TOL <= pos and pos + dur <= s + d + TOL
        hits, how = self._name_hits(self.video, names)
        good = [e for e in hits if covers(e) is not False]
        if good:
            return min(good, key=lambda e: len(e['key'])), how
        if len(self.video) <= 400:              # last resort: timecode only (probes every file once)
            tc = [e for e in self.video if covers(e)]
            if len(tc) == 1:
                return tc[0], 'timecode'
            if len(tc) > 1:
                return None, '%d bestanden met dezelfde timecode, geen naam die past' % len(tc)
        return None, ('naam gevonden maar timecode past niet' if hits else 'niet gevonden')
