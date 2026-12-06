#!/usr/bin/env python3
"""
aaf2drt: Avid link-to AAF + OP-Atom MXF  ->  trimmed poly-WAVs + DaVinci Resolve timeline (.drt)

  python aaf2drt.py --aaf film.aaf --out /path/to/handoff [--template template.drt] [--handles 10]

Output folder: <out>/Audio/*.wav (one poly-WAV per timeline clip, all iso channels, handles)
               <out>/<sequence>.drt
"""
import argparse, json, math, os, re, struct, subprocess, sys, datetime
from fractions import Fraction
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
# data files (template.drt, fl_base.json) live next to the code, or in the bundle when frozen
RES = getattr(sys, '_MEIPASS', HERE)
import aafmodel, flmodel, polyplan, gen, codec, sources, ptxmodel

FPS = 24.0
RATE = Fraction(24)
PATHMAP = []   # [(mac_prefix, local_prefix)] for running on another machine


def local(p):
    for a, b in PATHMAP:
        if p.startswith(a):
            return b + p[len(a):]
    return p


def macp(p):
    for a, b in PATHMAP:
        if p.startswith(b):
            return a + p[len(b):]
    return p


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- audio rendering
def ffmpeg_bin():
    return os.environ.get('FFMPEG', 'ffmpeg')


def decode_segment(path, start_sample, n, sr):
    """Decode n samples starting at start_sample from a mono MXF/WAV -> int32 left-justified."""
    if n <= 0:
        raise ValueError('decode_segment: lengte %d samples voor %s' % (n, path))
    s0 = max(0, start_sample)
    coarse = max(0, s0 - sr)                 # seek to ~1 s before, then trim sample-accurately
    cmd = [ffmpeg_bin(), '-v', 'error', '-nostdin']
    if coarse:
        cmd += ['-ss', '%.6f' % (coarse / sr)]
    cmd += ['-i', path, '-map', '0:a:0',
            '-af', 'atrim=start_sample=%d:end_sample=%d' % (s0 - coarse, s0 - coarse + n),
            '-f', 's32le', '-acodec', 'pcm_s32le', '-']
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError('ffmpeg: %s' % p.stderr.decode(errors='replace')[:300])
    a = np.frombuffer(p.stdout, dtype='<i4').astype(np.int32)
    out = np.zeros(n, dtype=np.int32)
    off = -start_sample if start_sample < 0 else 0
    m = min(len(a), n - off)
    if m > 0:
        out[off:off + m] = a[:m]
    return out


def ixml(names):
    tr = ''.join('<TRACK><CHANNEL_INDEX>%d</CHANNEL_INDEX><INTERLEAVE_INDEX>%d</INTERLEAVE_INDEX><NAME>%s</NAME></TRACK>'
                 % (i + 1, i + 1, n) for i, n in enumerate(names))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<BWFXML><IXML_VERSION>2.10</IXML_VERSION><TRACK_LIST><TRACK_COUNT>%d'
            '</TRACK_COUNT>%s</TRACK_LIST></BWFXML>' % (len(names), tr)).encode()


def write_bwf(path, samples, sr, bits, timeref, names, description=''):
    n, ch = samples.shape
    bps = bits // 8
    sh = samples >> (32 - bits)
    if bps == 3:
        raw = sh.astype('<i4').view(np.uint8).reshape(n, ch, 4)[:, :, :3].tobytes()
    elif bps == 2:
        raw = sh.astype('<i2').tobytes()
    else:
        raw = sh.astype('<i4').tobytes()
    bext = bytearray(602)
    d = description.encode('ascii', 'replace')[:256]
    bext[0:len(d)] = d
    o = b'aaf2drt'; bext[256:256 + len(o)] = o
    now = datetime.datetime.now()
    bext[320:330] = now.strftime('%Y-%m-%d').encode(); bext[330:338] = now.strftime('%H:%M:%S').encode()
    bext[338:346] = struct.pack('<Q', int(timeref))
    bext[346:348] = struct.pack('<H', 1)
    fmt = struct.pack('<HHIIHH', 1, ch, sr, sr * ch * bps, ch * bps, bits)
    chunks = [(b'bext', bytes(bext)), (b'fmt ', fmt), (b'iXML', ixml(names))]
    body = bytearray()
    for cid, b in chunks:
        body += cid + struct.pack('<I', len(b)) + b + (b'\0' if len(b) & 1 else b'')
    body += b'data' + struct.pack('<I', len(raw)) + raw + (b'\0' if len(raw) & 1 else b'')
    with open(path, 'wb') as fh:
        fh.write(b'RIFF' + struct.pack('<I', len(body) + 4) + b'WAVE' + bytes(body))


def wav_matches(path, size, timeref, description):
    """True when an existing poly-WAV from an earlier run holds exactly this segment: same size and the same
    bext time reference (tape position of the first sample) and description. Size alone is not enough:
    a run with other source positions (e.g. an older version) writes files of identical size."""
    try:
        if abs(os.path.getsize(path) - size) >= 64:
            return False
        with open(path, 'rb') as fh:
            head = fh.read(12 + 8 + 602)
        if head[:4] != b'RIFF' or head[8:12] != b'WAVE' or head[12:16] != b'bext':
            return False
        bext = head[20:20 + 602]
        if struct.unpack('<Q', bext[338:346])[0] != int(timeref):
            return False
        d = description.encode('ascii', 'replace')[:256]
        return bext[:256].rstrip(b'\0') == d.rstrip(b'\0')
    except OSError:
        return False


def probe_audio(path):
    """(sample_rate, bits) of an audio MXF via ffmpeg -i stderr parsing (works without ffprobe)."""
    p = subprocess.run([ffmpeg_bin(), '-hide_banner', '-nostdin', '-i', path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    t = p.stderr.decode(errors='replace')
    m = re.search(r'Audio: pcm_s(\d+)\w*, (\d+) Hz', t)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.search(r'Audio: .*?, (\d+) Hz', t)
    return (int(m.group(1)) if m else 48000), 24


# codecs that can be cut on any frame without re-encoding AND written back as Avid OP-Atom MXF (what the media pool
# entry describes; a .mov behind an 'MXF OP-Atom' entry stays offline in Resolve)
TRIM_CODECS = ('dnxhd',)
AVID_MANUFACTURER = '1147758441'           # 'Digi': Avid's own AAX plugins (D-Verb, EQ3, Pro Compressor, ...)


def frames_to_tc(frames, fps):
    fps = int(round(fps))
    f = frames % fps; s_ = frames // fps
    return '%02d:%02d:%02d:%02d' % (s_ // 3600 % 24, s_ // 60 % 60, s_ % 60, f)


def make_video_segments(src, info, ranges, video_dir, gap_seconds=1.0, whole_only=False):
    """Trimmed copies of one video file: the used ranges (media frames, handles included) are merged when they
    overlap or lie less than gap_seconds apart, and each stretch is cut without re-encoding (stream copy) into
    an Avid OP-Atom MXF with the matching start timecode (DNxHD/DNxHR; other codecs are copied whole).
    Returns [(first frame, end frame, mac path, info of the copy)]."""
    import shutil
    os.makedirs(video_dir, exist_ok=True)
    mf = info.get('fps') or FPS
    total = int(info.get('frames') or 0)
    stem = os.path.splitext(os.path.basename(src))[0]
    def whole():
        dst = os.path.join(video_dir, os.path.basename(src))
        if not (os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src)):
            log('  video kopiëren (volledig, %s wordt niet ingekort): %s' % (info.get('codec'), os.path.basename(src)))
            shutil.copy2(src, dst + '.part'); os.replace(dst + '.part', dst)
        return [(0, total or 10 ** 9, macp(dst), info)]
    if whole_only or (info.get('codec') or '').lower() not in TRIM_CODECS or not src.lower().endswith('.mxf'):
        return whole()
    merged = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + gap_seconds * mf:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = []
    tc0 = gen.tc_to_frames(info.get('tc') or '00:00:00:00', int(round(mf)))
    step = int(round(mf / FPS)) if abs(mf / FPS - round(mf / FPS)) < 1e-6 and mf > FPS else 1
    for k, (a, b) in enumerate(merged):
        a -= a % step                          # start on a timeline frame (e.g. an even frame of 50p in 25p)
        if total:
            a, b = max(0, a), min(total, b)
        if b <= a:
            continue
        dst = os.path.join(video_dir, '%s_%03d.mxf' % (stem, k + 1))
        tcs = frames_to_tc(tc0 + a, mf)
        seg = dict(info, tc=tcs, frames=b - a)
        ok = False
        if os.path.exists(dst):
            have = probe_video(dst)
            ok = have.get('frames') == b - a and have.get('tc') == tcs
        if not ok:
            log('  video inkorten: %s frames %d-%d (%s)' % (os.path.basename(src), a, b, tcs))
            cmd = [ffmpeg_bin(), '-hide_banner', '-nostdin', '-y', '-ss', '%.6f' % (a / mf), '-i', src,
                   '-map', '0:v:0', '-frames:v', str(b - a), '-c', 'copy', '-timecode', tcs,
                   '-f', 'mxf_opatom', dst + '.part']
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if p.returncode:
                log('  video inkorten lukte niet (%s), volledige kopie: %s'
                    % (p.stderr.decode(errors='replace').strip().splitlines()[-1:] or ['?'], os.path.basename(src)))
                try:
                    os.remove(dst + '.part')
                except OSError:
                    pass
                return whole()
            os.replace(dst + '.part', dst)
        seg['mtime'] = os.path.getmtime(dst)
        out.append((a, b, macp(dst), seg))
    return out


def probe_video(path):
    p = subprocess.run([ffmpeg_bin(), '-hide_banner', '-nostdin', '-i', path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    t = p.stderr.decode(errors='replace')
    info = {'mtime': os.path.getmtime(path)}
    try:
        info['birth'] = os.stat(path).st_birthtime
    except AttributeError:
        pass
    m = re.search(r'Video: (\w+)', t); info['codec'] = m.group(1) if m else None
    m = re.search(r', (\d{2,5})x(\d{2,5})', t)
    if m: info['w'], info['h'] = int(m.group(1)), int(m.group(2))
    m = re.search(r'timecode\s*:\s*([0-9:;]+)', t); info['tc'] = m.group(1) if m else '00:00:00:00'
    info['has_tc'] = bool(m)
    m = re.search(r'reel_name\s*:\s*(.+)', t); info['reel'] = m.group(1).strip() if m else None
    m = re.search(r'material_package_name\s*:\s*(.+)', t); info['mat_name'] = m.group(1).strip() if m else None
    m = re.search(r'bitrate: (\d+) kb/s', t); info['bitrate'] = int(m.group(1)) * 1000 if m else 0
    m = re.search(r'Video:.*?, (\d+(?:\.\d+)?) fps', t) or re.search(r'Video:.*?, (\d+(?:\.\d+)?) tbr', t)
    if m:
        v = float(m.group(1))
        # ffmpeg rounds NTSC rates: 23.98 / 29.97 / 59.94
        for exact in (24000 / 1001, 30000 / 1001, 60000 / 1001):
            if abs(v - exact) < 0.01: v = exact
        info['fps'] = v
    m = re.search(r'Duration: (\d+):(\d+):(\d+)\.(\d+)', t)
    if m:
        secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + float('0.' + m.group(4))
        info['frames'] = int(round(secs * (info.get('fps') or FPS)))
    return info


def tc_seconds(info):
    """Start of a probed video file on its own timecode, in seconds (None without timecode)."""
    if not info or not info.get('has_tc'):
        return None
    fps = info.get('fps') or FPS
    return gen.tc_to_frames(info['tc'], int(round(fps))) / fps


def link_audio_clip(SRC, plan, it, label, stereo_track, pan_pts, tc, folder_id, linked_audio, media_xml, bt_ids,
                    xml, report):
    """Link to: put an audio clip on its original recorder file. True when done, else the reason it was not."""
    L = plan.get('link') or {}
    if not L:
        return 'geen broninformatie'
    stereo = len(L['ptns']) == 2
    e, how = SRC.find_audio(L['names'], float(L['pos']), float(L['dur']), None)
    if e is None:
        return how
    ptn = L['ptns'][0]
    ptns_all = [c.get('ptn') for c in plan['channels']]
    if e['nch'] == 1:
        idx = 0                                   # one file per channel (e.g. Tentacle, split mono)
    elif ptn and all(ptns_all) and max(ptns_all) <= e['nch']:
        idx = ptn - 1                             # Avid's track number is the channel in the recorder file
    elif e['nch'] == len(ptns_all):
        idx = plan['pick_index']                  # same channels, numbered differently: same position
    else:
        return 'kanaal %s past niet in een %d-kanaals bestand' % (ptn, e['nch'])
    if stereo and not (e['nch'] == 2 and L['ptns'] == [1, 2]):
        return 'stereoclip uit kanalen %s van een %d-kanaals bestand' % (L['ptns'], e['nch'])
    if e['path'] not in linked_audio:
        names = e['names'] if len(e['names']) == e['nch'] else \
            [c.get('name') or 'CH%d' % (k + 1) for k, c in enumerate(plan['channels'])][:e['nch']]
        names += ['CH%d' % (k + 1) for k in range(len(names), e['nch'])]
        fn = os.path.basename(e['path'])
        iid, bid, mx = gen.mp_audio_item(folder_id, fn, macp(os.path.dirname(e['path'])), e['nch'], e['sr'],
                                         e['frames'], e['start'], e['bits'])
        media_xml.append(mx); bt_ids.append((bid, gen.audio_metadata_blob(fn, names, ixml(names), plan['master'] or '')))
        linked_audio[e['path']] = (iid, e)
        log('  gelinkt: %s  %d ch (%s)' % (fn, e['nch'], how))
    iid, e = linked_audio[e['path']]
    inn = int(round((float(L['pos']) - e['start']) * FPS)) + it['trim_head']
    codes = gen.channel_code(e['nch'], idx + 1, stereo=stereo and stereo_track)
    notes = [] if how == 'naam' else ['gelinkt op timecode (geen naam die overeenkwam)']
    effects_hex, clipfx = audio_effects(it, plan, pan_pts, notes)
    fn = os.path.basename(e['path'])
    c = dict(start=tc + it['r_start'], duration=it['r_length'], **{'in': inn},
             name=(it['clips'][0].mob.name if it['clips'][0].mob is not None else fn),
             media_ref=iid, media_start=e['start'], path=macp(e['path']), reel=plan['tape'],
             media_frames=int(round(e['frames'] / e['sr'] * FPS)), codes=codes, stereo=stereo and stereo_track,
             effects_hex=effects_hex, clipfx=clipfx, flags=2 if it.get('pt_muted') else 0)
    xml.append(gen.ti_audio_clip(c))
    report.append({'track': label, 'start': tc + it['r_start'], 'file': fn, 'linked': True,
                   'channel': idx + 1, 'channels': e['nch'], 'status': 'ok', **({'notes': notes} if notes else {})})
    return True


def link_video_clip(SRC, r, it, t, ti_, tc):
    """Link to: (mac path of the original, r with pos inside it) or (None, reason)."""
    master, _, _ = polyplan.master_of(r['chain'])
    tape, _, _, tstart = polyplan.tape_info(r['mob'])
    names = polyplan.link_names(master, {'file_mob': r['mob'], 'tape': tape.name if tape is not None else None})
    pos = float(polyplan.tape_tc_start(tape) + tstart + r['pos'])
    e, how = SRC.find_video(names, pos, it['r_length'] / FPS, tc_seconds)
    if e is None:
        log('  video %s @ %s: Link to: %s, Avid-media gebruikt' % (master.name if master is not None else '?',
                                                                    tc + it['r_start'], how))
        return None, 'Link to: %s, Avid-media gebruikt' % how
    info = SRC._probe(e)
    s0 = tc_seconds(info)
    r = dict(r, pos=(pos - s0) if s0 is not None else r['pos'])
    return macp(e['path']), r


def eq3_to_resolve(eq, notes):
    """Avid EQ3 7-Band settings -> Resolve's 6-band clip EQ. HPF/LPF and LF/HF map 1:1; Resolve has two
    mid bells for EQ3's three (LMF, MF, HMF): the two that do something are kept, by largest gain."""
    on = lambda n: bool(eq.get('l_in %d' % n))
    band = lambda n: {'on': on(n), 'freq': eq.get('d_frq%d' % n), 'gain': eq.get('d_gai%d' % n, 0.0),
                      'q': eq.get('d_bnd%d' % n, 1.0), 'type': 0}
    mids = [band(n) for n in (3, 4, 5)]
    active = [m for m in mids if m['on'] and abs(m['gain'] or 0) > 0.05]
    if len(active) > 2:
        active = sorted(active, key=lambda m: -abs(m['gain']))[:2]
        notes.append('EQ3: drie actieve middenbanden, de twee sterkste behouden')
    chosen = sorted(active, key=lambda m: m['freq'] or 0)
    rest = [m for m in mids if m not in chosen]
    while len(chosen) < 2:
        m = dict(rest.pop(0)); m['gain'] = 0.0; chosen.append(m)
    b3, b4 = sorted(chosen, key=lambda m: m['freq'] or 0)
    return [{'on': on(1), 'freq': eq.get('d_frq1')}, band(2), b3, b4, band(6),
            {'on': on(7), 'freq': eq.get('d_frq7')}]


def eq3_to_channel_eq(eq, notes):
    """Avid EQ3 7-Band on a track -> Fairlight channel EQ (flmodel.channel_eq). Same band choice as the clip EQ
    (two of EQ3's three mid bells); LF/HF become shelves, input + output gain the EQ gain."""
    b = eq3_to_resolve(eq, notes)
    slope = lambda k: [6, 12, 18, 24][k] if isinstance(k, int) and 0 <= k < 4 else 12
    hp, lp = dict(b[0]), dict(b[5])
    hp['slope'] = slope(eq.get('l_hpfs')); lp['slope'] = slope(eq.get('l_lpfs'))
    if hp['on'] and not 30 <= (hp['freq'] or 30) <= 399:
        notes.append('EQ3 high-pass %.0f Hz -> %d Hz (Fairlight: 30-399 Hz)'
                     % (hp['freq'], min(399, max(30, hp['freq']))))
    if lp['on'] and not 1400 <= (lp['freq'] or 22000) <= 22000:
        notes.append('EQ3 low-pass %.0f Hz -> %d Hz (Fairlight: 1,4-22 kHz)'
                     % (lp['freq'], min(22000, max(1400, lp['freq']))))
    mids = [dict(x, type=t) for x, t in zip(b[1:5], ('low_shelf', 'bell', 'bell', 'high_shelf'))]
    for m in mids:
        if m['on'] and abs(m.get('gain') or 0) > 20:
            notes.append('EQ3 %+.1f dB bij %.0f Hz -> %+d dB (Fairlight: max 20 dB)'
                         % (m['gain'], m['freq'], 20 if m['gain'] > 0 else -20))
    gain = eq.get('d_inpt', 0.0) + eq.get('d_outp', 0.0)
    if abs(gain) > 20:
        notes.append('EQ3 in- en uitgangsversterking %+.1f dB -> %+d dB' % (gain, 20 if gain > 0 else -20))
    return flmodel.channel_eq([hp] + mids + [lp], gain)


# D-Verb room -> Fairlight room (length, width, height in m); Fairlight allows L 3-30, W 4-40, H 2-10
DVERB_ROOMS = {'Hall': [(15, 12, 6), (22, 17, 8), (30, 24, 10)],
               'Church': [(18, 12, 8), (24, 16, 10), (30, 20, 10)],
               'Plate': [(6, 5, 3), (8, 6, 3), (10, 8, 4)],
               'Room 1': [(5, 4, 2.7), (8, 6, 3), (12, 9, 4)],
               'Room 2': [(4, 4, 2.5), (6, 5, 3), (9, 7, 3.5)],
               'Ambient': [(4, 4, 2.5), (6, 5, 3), (8, 7, 3)],
               'Non-Lin': [(4, 4, 2.5), (6, 5, 3), (9, 7, 3.5)]}
FL_PREDELAY = [(0, 0.5), (10, 0.6), (27, 0.75), (55, 0.9), (200, 1.0)]   # ms -> v (positive half)


def dverb_to_fairlight(d, notes):
    """D-Verb settings -> Fairlight Reverb normalized parameters (an approximation: different reverbs)."""
    lg = lambda v, lo, r: math.log(max(v, lo) / lo) / math.log(r)
    L, W, H = DVERB_ROOMS[d['algo']][['Small', 'Medium', 'Large'].index(d['size'])]
    dec = d['decay']
    if dec > 4.0:
        notes.append('D-Verb decay %s ingekort tot 4 s (maximum van Fairlight Reverb)'
                     % ('oneindig' if dec == float('inf') else '%.1f s' % dec))
        dec = 4.0
    if d['algo'] == 'Non-Lin':
        notes.append('D-Verb Non-Lin benaderd met een gewone galm')
    pd = min(d['predelay'], 200.0)
    for (a, va), (b, vb) in zip(FL_PREDELAY, FL_PREDELAY[1:]):
        if pd <= b:
            pdv = va + (vb - va) * (pd - a) / (b - a); break
    cut = min(d['hf_cut'], d['lp'] or 20000.0)
    hi_f = lg(min(cut, 16000.0), 1000.0, 16.0)
    if cut >= 15000:
        hi_g = 0.75                                   # 0 dB: no damping
    else:
        hi_g = 0.0 if d['lp'] and d['lp'] <= d['hf_cut'] else 0.25   # LP: -18 dB, HF cut: -12 dB
    return {'Room Height': lg(H, 2, 5), 'Room Length': lg(L, 3, 10), 'Room Width': lg(W, 4, 10),
            'Room Size': lg(L * W, 12, 100), 'Pre-Delay': pdv, 'T@-60dB': lg(dec * 1000, 100, 40),
            'Dry/Wet': d['mix'] / 100.0,
            'Early Refl. high Freq': hi_f, 'Late Rev. high Freq': hi_f,
            'Early Refl. high Gain': hi_g, 'Late Rev. high Gain': hi_g}


def clip_plugins(ops, notes):
    """Real-time AudioSuite plugins on a clip -> (extra dB, clip EQ bands or None, clip FX records).
    Avid's own plugins are translated (EQ3 -> clip EQ, D-Verb -> Fairlight Reverb); third-party JUCE plugins
    keep their exact settings and go to the Audio Unit version of the same plugin."""
    extra_db, bands, reverb = 0.0, None, None
    fx = []
    for o in ops or []:
        if o.get('op') != 'Audio Suite Plugin':
            continue
        name = o.get('_EFFECT_PLUGIN_NAME')
        if name == 'EQ3 7-Band' and o.get('_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS') and bands is None:
            eq = aafmodel.eq3_bands(o['_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS'])
            bands = eq3_to_resolve(eq, notes)
            extra_db += eq.get('d_inpt', 0.0) + eq.get('d_outp', 0.0)
        elif name == 'D-Verb' and o.get('_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS') and reverb is None:
            d = aafmodel.dverb_params(o['_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS'])
            if d is None:
                notes.append('D-Verb: instellingen onleesbaar'); continue
            reverb = dverb_to_fairlight(d, notes)
            fx.append(gen.reverb_record(reverb))
            extra_db += d['input_db']
            notes.append('D-Verb %s %s, decay %.2f s, mix %d%% -> Fairlight Reverb'
                         % (d['algo'], d['size'], min(d['decay'], 99), round(d['mix'])))
        elif name and aafmodel.juce_state(o.get('_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS')) \
                and str(o.get('_EFFECT_PLUGIN_MANUFACTURER_ID', '')).isdigit() \
                and str(o.get('_EFFECT_PLUGIN_PRODUCT_ID', '')).isdigit():
            st = aafmodel.juce_state(o['_AUDIO_SUITE_EFFECT_0_ALL_CHUNKS'])
            fx.append(gen.au_record(o['_EFFECT_PLUGIN_MANUFACTURER_ID'], o['_EFFECT_PLUGIN_PRODUCT_ID'], name, st))
            notes.append('%s meegenomen als Audio Unit met dezelfde instellingen (moet in Resolve geïnstalleerd zijn)'
                         % name)
        elif name:
            notes.append('plugin niet vertaald: %s' % name)
    return extra_db, bands, fx


def audio_effects(it, plan, pan_pts, notes=None):
    """Clip gain (constant + Avid volume keyframes), track pan and clip EQ -> EffectFiltersBA hex."""
    notes = [] if notes is None else notes
    db, kf = aafmodel.gain_db(it['ops'])
    plug_db, eq_bands, fx_records = clip_plugins(it['ops'], notes)
    if eq_bands is None and it.get('pt_eq'):
        eq_bands = it['pt_eq']
    db += plug_db
    head = float(plan['head']) * FPS             # file frame at the (untrimmed) clip start
    L = it['length']
    groups = []
    vol = None
    if kf:
        pts = [(head + t * L, v + db) for t, v in kf]
        vol = (95, gen.keyframe_bytes_generic(pts))
    elif abs(db) > 1e-6:
        vol = (95, db)
    if vol is not None:
        groups.append((124, [vol], 5))
    if pan_pts:
        s0, s1 = it['start'], it['start'] + L
        inside = [(x, v) for x, v in pan_pts if s0 < x < s1]
        v0 = aafmodel.value_at(pan_pts, s0); v1 = aafmodel.value_at(pan_pts, s1 - 1)
        vals = [v0, v1] + [v for _, v in inside]
        if max(vals) - min(vals) < 1e-6:
            if abs(v0) > 1e-6:
                if not groups: groups.append((124, [], 5))
                groups.append((144, [(96, v0)], 1))
        else:
            pts = [(head, v0)] + [(head + (x - s0), v) for x, v in inside] + [(head + L - 1, v1)]
            if not groups: groups.append((124, [], 5))
            groups.append((144, [(96, gen.keyframe_bytes_generic(pts))], 1))
    extra = gen.clip_eq_effects(eq_bands) if eq_bands else None
    clipfx = gen.clip_fx(fx_records) if fx_records else None
    return (gen.effect_blob(groups, extra) if (groups or extra) else None), clipfx


# ---------------------------------------------------------------- Pro Tools AAF
def pt_pair_tracks(tracks, slots):
    """A Pro Tools AAF writes every channel as its own mono track: a stereo track 'FX 1' becomes two tracks
    'FX 1' in a row, with mono media per channel and no Avid track format. Merge such a pair into one stereo
    track whose clips combine the L and R source clips (like Avid's channel combiner). Avid AAFs are left alone."""
    audio = [t for t in tracks if t['kind'] == 'audio']
    if any(aafmodel.track_format(slots[t['slot']]) != 1 for t in audio):
        return tracks
    out, i, merged, left = [], 0, 0, 0
    while i < len(tracks):
        t = tracks[i]
        run = 1
        while (t['kind'] == 'audio' and t['name'] and i + run < len(tracks)
               and tracks[i + run]['kind'] == 'audio' and tracks[i + run]['name'] == t['name']):
            run += 1
        if run == 2:
            m, n_un = pt_merge(t, tracks[i + 1])
            out.append(m); merged += 1; left += n_un
        else:
            for k in range(run):
                x = dict(tracks[i + k]); x['pt_k'] = k
                if run > 1:
                    x['name'] = '%s %d' % (t['name'], k + 1)
                out.append(x)
            if run > 2:
                log('  %s: %d kanalen, blijven losse monotracks' % (t['name'], run))
        i += run
    if merged:
        log('Pro Tools-AAF: %d stereotracks samengevoegd uit L/R-paren%s'
            % (merged, ' (%d clips zonder tegenhanger, mono gelaten)' % left if left else ''))
    return out


def pt_merge(L, R):
    rclips = {}
    for it in R['items']:
        if it['kind'] == 'clip':
            rclips.setdefault((it['start'], it['length']), []).append(it)
    items, unmatched = [], 0
    for it in L['items']:
        if it['kind'] == 'clip':
            r = rclips.get((it['start'], it['length']))
            if r and len(it['clips']) == 1 and len(r[0]['clips']) == 1:
                it = dict(it)
                it['clips'] = [it['clips'][0], r.pop(0)['clips'][0]]
                it['combiner'] = True
            else:
                unmatched += 1
        items.append(it)
    m = dict(L)
    m.update(items=items, pt_stereo=True, pt_k=0)
    return m, unmatched


def pt_apply(ptx, t, items, tc, fps):
    """Clip gain and mutes from the Pro Tools session, matched by track, channel and position."""
    name = t['name']
    k = t.get('pt_k', 0)
    base = name
    if not any(p['track'] == base for p in ptx.placements):
        base = name.rsplit(' ', 1)[0]                      # 'mu juist 3' -> 'mu juist', channel 3
    sr = ptx.rate
    for it in items:
        if it['kind'] != 'clip':
            continue
        s = int(round(it['r_start'] * sr / fps)); e = int(round((it['r_start'] + it['r_length']) * sr / fps))
        p = ptx.lookup(base, k, s, e)
        if p is None:
            continue
        if p['muted']:
            it['pt_muted'] = True
        if p.get('eq'):
            it['pt_eq'] = p['eq']
        if abs(p['gain_db']) > 0.01:
            it['ops'] = list(it['ops']) + [{'op': 'Audio Gain', 'params': {'Amplitude': 10 ** (p['gain_db'] / 20)}}]


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--aaf', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--template', default=os.path.join(RES, 'template.drt'))
    ap.add_argument('--handles', type=int, default=10)
    ap.add_argument('--name', default=None)
    ap.add_argument('--plan-only', action='store_true')
    ap.add_argument('--copy-video', action='store_true',
                    help='copy the used video into OUT/Video (trimmed to the used parts plus handles) and use the copies')
    ap.add_argument('--video-handles', type=int, default=None,
                    help='handles (timeline frames) for the trimmed video copies; default: same as --handles')
    ap.add_argument('--path-map', action='append', default=[], help='MACPREFIX=LOCALPREFIX')
    ap.add_argument('--mode', choices=('consolidate', 'copyall', 'link'), default='consolidate',
                    help='consolidate: used parts plus handles (default); copyall: whole source files; '
                         'link: link to the original files in --source-dir (searched recursively)')
    ap.add_argument('--source-dir', action='append', default=[],
                    help='folder with the original camera and sound files (Link to); may be given more than once')
    ap.add_argument('--ptx', default=None,
                    help='Pro Tools-sessie (.ptx) waar de AAF uit komt: clip gain en gemute clips worden overgenomen')
    ap.add_argument('--no-pt-pairs', action='store_true',
                    help='Pro Tools-AAF: stereotracks niet samenvoegen (laat L en R als losse monotracks)')
    args = ap.parse_args()
    polyplan.HANDLE_FRAMES = max(0, args.handles)
    if args.video_handles is None:
        args.video_handles = args.handles
    args.video_handles = max(0, args.video_handles)
    for m in args.path_map:
        a, b = m.split('=', 1); PATHMAP.append((a, b))
    if args.mode == 'copyall':
        args.copy_video = True                   # whole files, see make_video_segments(whole_only=...)
    if args.mode == 'link':
        args.copy_video = False
    SRC = None
    if args.mode == 'link':
        if not args.source_dir:
            log('Link to: geen bronmap opgegeven, de Avid-media worden gebruikt')
        else:
            SRC = sources.SourceIndex(args.source_dir, probe_video, local=local, log=log)
    linked_audio = {}      # original path -> (media id, info)

    f, top, tc, tracks = aafmodel.load(args.aaf)
    global FPS, RATE
    rates = [aafmodel.frac(s.edit_rate) for s in top.slots if getattr(s, 'edit_rate', None)]
    RATE = max(set(rates), key=rates.count) if rates else Fraction(24)
    FPS = float(RATE)
    gen.FPS, gen.FPS_NOM = FPS, int(round(FPS))
    log('Framerate: %.3f fps' % FPS)
    seqname = args.name or top.name
    safe = re.sub(r'[^\w\-. ]+', '_', seqname)
    audio_dir = os.path.join(os.path.abspath(args.out), 'Audio')
    os.makedirs(audio_dir, exist_ok=True)
    T = gen.Template(args.template)
    folder_id = re.search(r'<Sm2MpFolder DbId="([^"]+)"', T.mp).group(1)
    slots = {s.slot_id: s for s in top.slots}
    PTX = None
    if args.ptx:
        PTX = ptxmodel.Session(args.ptx)
        log('Pro Tools-sessie: %d clips, %d gemute, %d met clip gain'
            % (len(PTX.placements), sum(p['muted'] for p in PTX.placements),
               sum(1 for p in PTX.placements if abs(p['gain_db']) > 0.01)))
    if not args.no_pt_pairs:
        tracks = pt_pair_tracks(tracks, slots)

    media_xml, bt_ids = [], []
    rendered = {}          # plan key -> (filename, info)
    probe_cache = {}
    counter = {}
    audio_tracks = []
    report = []
    log('Audio ...')
    n_audio = 0
    for t in tracks:
        if t['kind'] != 'audio':
            continue
        n_audio += 1
        label = t['name'] or 'A%d' % n_audio          # unnamed Avid tracks: A1, A2, ... in log and report
        stereo_track = t.get('pt_stereo') or aafmodel.track_format(slots[t['slot']]) == 2
        items = aafmodel.resolve_edits(t['items'])
        if PTX is not None:
            pt_apply(PTX, t, items, tc, FPS)
        pan_pts = aafmodel.track_pan_points(t['track_ops'], slots[t['slot']].segment.length or 0)
        xml = []
        for i, it in enumerate(items):
            if it['kind'] == 'clip':
                plan = polyplan.plan_clip(it['clips'], it['length'], RATE, it.get('native_rate', False),
                                          whole=args.mode == 'copyall')
                if plan is not None and plan.get('error'):
                    log('  clip buiten mediabestand: %s  (positie %.2fs, bestand %ss)  %s'
                        % (plan['master'], plan['file_pos'], '%.2f' % plan['file_dur'] if plan['file_dur'] is not None else '?', plan['path']))
                    report.append({'track': label, 'start': tc + it['r_start'], 'status': 'out_of_range',
                                   'file': plan['path'], 'file_pos': plan['file_pos'], 'file_dur': plan['file_dur']})
                    continue
                if plan is None or any(c['path'] is None for c in plan['channels']):
                    report.append({'track': label, 'start': tc + it['r_start'], 'status': 'unresolved'})
                    continue
                link_note = None
                if SRC is not None:
                    done_ = link_audio_clip(SRC, plan, it, label, stereo_track, pan_pts, tc, folder_id,
                                            linked_audio, media_xml, bt_ids, xml, report)
                    if done_ is True:
                        continue
                    link_note = 'Link to: %s, Avid-media gebruikt' % done_
                    log('  %s @ %s: %s' % (label, tc + it['r_start'], link_note))
                # trims at transitions move the clip head inside the planned segment
                key = (tuple((c['path'], float(c['file_offset'])) for c in plan['channels']), float(plan['seg_dur']))
                missing = [c['path'] for c in plan['channels'] if not os.path.exists(local(c['path']))]
                if missing and key not in rendered:
                    log('  ontbrekende media: %s' % missing[0])
                    report.append({'track': label, 'start': tc + it['r_start'], 'status': 'missing', 'file': missing[0]})
                    continue
                if key not in rendered:
                    p0 = plan['channels'][plan['pick_index']]['path']
                    if p0 not in probe_cache:
                        probe_cache[p0] = probe_audio(local(p0)) if os.path.exists(local(p0)) else (48000, 24)
                    sr, bits = probe_cache[p0]
                    n = int(round(plan['seg_dur'] * sr))
                    base = re.sub(r'[^\w\-]+', '_', (plan['master'] or plan['tape'] or 'clip'))
                    counter[base] = counter.get(base, 0) + 1
                    fn = '%s_%03d.wav' % (base, counter[base])
                    names = [c.get('name') or 'CH%d' % (k + 1) for k, c in enumerate(plan['channels'])]
                    outp = os.path.join(audio_dir, fn)
                    expected = 44 + 610 + 8 + len(ixml(names)) + 8 + 16 + n * len(plan['channels']) * (bits // 8)
                    timeref = round(plan['tape_seg_start'] * sr)
                    if not args.plan_only and not wav_matches(outp, expected, timeref, plan['master'] or ''):
                        cols = [decode_segment(local(c['path']), int(round(c['file_offset'] * sr)), n, sr) for c in plan['channels']]
                        write_bwf(os.path.join(audio_dir, fn), np.stack(cols, axis=1), sr, bits,
                                  timeref, names, description=plan['master'] or '')
                    info = {'ch': len(plan['channels']), 'sr': sr, 'bits': bits, 'frames': n,
                            'start': float(plan['tape_seg_start'])}
                    iid, bid, mx = gen.mp_audio_item(folder_id, fn, macp(audio_dir), info['ch'], sr, n, info['start'], bits)
                    media_xml.append(mx); bt_ids.append((bid, gen.audio_metadata_blob(fn, names, ixml(names), plan['master'] or '')))
                    rendered[key] = (fn, info, iid)
                    log('  %s  %d ch  %.1fs' % (fn, info['ch'], n / sr))
                fn, info, iid = rendered[key]
                inn = int(round(plan['head'] * FPS)) + it['trim_head']
                stereo = plan['stereo'] and stereo_track
                codes = gen.channel_code(info['ch'], plan['pick_index'] + 1, stereo=stereo)
                notes = []
                effects_hex, clipfx = audio_effects(it, plan, pan_pts, notes)
                c = dict(start=tc + it['r_start'], duration=it['r_length'], **{'in': inn},
                         name=(it['clips'][0].mob.name if it['clips'][0].mob is not None else fn),
                         media_ref=iid, media_start=info['start'], path=macp(os.path.join(audio_dir, fn)), reel=plan['tape'],
                         media_frames=int(round(info['frames'] / info['sr'] * FPS)), codes=codes, stereo=stereo,
                         effects_hex=effects_hex, clipfx=clipfx, flags=2 if it.get('pt_muted') else 0)
                xml.append(gen.ti_audio_clip(c))
                if link_note:
                    notes.insert(0, link_note)
                report.append({'track': label, 'start': tc + it['r_start'], 'file': fn,
                               'channel': plan['pick_index'] + 1, 'channels': info['ch'], 'status': 'ok',
                               **({'notes': notes} if notes else {})})
                for n_ in notes:
                    log('  %s @ %s: %s' % (label, tc + it['r_start'], n_))
            elif it['kind'] == 'transition':
                L = items[i - 1]['kind'] if i > 0 else None
                R = items[i + 1]['kind'] if i + 1 < len(items) else None
                cut, ln = it['cut'], it['length']
                if L == 'clip' and R == 'clip': pos, align = 2, (1 if cut == 0 else 3 if cut == ln else 2)
                elif R == 'clip': pos, align = 1, 1
                else: pos, align = 3, 3
                xml.append(gen.ti_transition(tc + it['start'], ln, align, pos))
        inserts, track_eq, eq_slot = [], None, None
        for pl in sorted(t.get('track_plugins') or [], key=lambda q: int(q.get('insert') or 0)):
            tnotes, done, insert = [], False, None
            avid_own = str(pl.get('manufacturer') or '') == AVID_MANUFACTURER
            if len(inserts) >= flmodel.MAX_INSERTS:
                tnotes.append('%s (insert %s) niet meegenomen: Fairlight heeft maar %d insert-vakken per spoor'
                              % (pl['name'], int(pl.get('insert') or 0) + 1, flmodel.MAX_INSERTS))
            elif pl['name'] == 'D-Verb' and pl.get('chunk'):
                d = aafmodel.dverb_params(pl['chunk'])
                if d is not None:
                    insert = flmodel.reverb_insert(dverb_to_fairlight(d, tnotes)); done = True
                    tnotes.append('D-Verb %s %s, decay %.2f s, mix %d%% -> Fairlight Reverb (insert)'
                                  % (d['algo'], d['size'], min(d['decay'], 99), round(d['mix'])))
                    if abs(d['input_db']) > 0.05:
                        tnotes.append('D-Verb input %.1f dB niet meegenomen (spoor-insert)' % d['input_db'])
                else:
                    tnotes.append('D-Verb: instellingen onleesbaar')
            elif pl['name'] == 'EQ3 7-Band' and pl.get('chunk') and track_eq is None:
                track_eq = eq3_to_channel_eq(aafmodel.eq3_bands(pl['chunk']), tnotes); done = True
                eq_slot = len(inserts)
                tnotes.insert(0, 'EQ3 7-Band -> EQ van het Fairlight-kanaal')
            elif pl['name'] == 'EQ3 7-Band' and track_eq is not None:
                tnotes.append('tweede EQ3 op dit spoor niet meegenomen: Fairlight heeft één kanaal-EQ')
            elif avid_own:
                # Avid's own plugins (EQ3, Pro Compressor, ...) exist only as AAX: nothing to load in Resolve
                tnotes.append('%s op het spoor is nog niet vertaald (Avid-plugin, bestaat niet in Resolve)'
                              % pl['name'])
            elif str(pl.get('manufacturer') or '').isdigit() and str(pl.get('product') or '').isdigit():
                # third-party plugin: same plugin as VST3 (JUCE class id). Avid's AAF carries no settings for
                # third-party track plugins, so unless it does, the plugin comes in with its default settings.
                st = aafmodel.juce_state(pl.get('chunk'))
                insert = flmodel.plugin_insert(flmodel.juce_vst3_id(pl['manufacturer'], pl['product']), pl['name'],
                                               flmodel.juce_vst3_state(st)); done = True
                tnotes.append('%s als VST3-insert meegenomen, %s (moet in Resolve geïnstalleerd zijn)'
                              % (pl['name'], 'met dezelfde instellingen' if st else
                                 'met standaardinstellingen: Avid zet de instellingen van spoor-plugins niet in de AAF'))
            else:
                tnotes.append('spoor-plugin niet vertaald: %s' % pl['name'])
            if insert is not None:
                inserts.append(insert)
            for n_ in tnotes:
                log('  %s (spoor): %s' % (label, n_))
            row = {'track': label, 'status': 'track_fx', 'plugin': pl['name'], 'translated': done, 'notes': tnotes}
            report.append(row)
            if done and insert is None:
                eq_row = row
        if track_eq is not None and eq_slot < len(inserts):
            n_ = 'EQ3 stond in Avid vóór %d andere plugin(s); Fairlight doet de EQ na de inserts (volgorde FX DY EQ, ' \
                 'aanpasbaar in de mixer)' % (len(inserts) - eq_slot)
            log('  %s (spoor): %s' % (label, n_))
            eq_row['notes'].append(n_)
        audio_tracks.append({'name': t['name'], 'subtype': 0 if stereo_track else 1, 'items_xml': xml,
                             'inserts': inserts, 'eq': track_eq})

    log('Video ...')
    vfields = lambda start: codec.blob_encode(codec.pb_encode([[1, 2, [[1, 2, [[21, 0, start]]], [4, 0, 1], [9, 0, 1]]],
                                                              [2, 2, bytes.fromhex('0000000000000006ffffffffffffffff')]]), 2, False).hex()
    vmedia = {}
    video_tracks = []
    # pass 1: resolve every video clip to its source file and the media frames it uses
    vclips = {}                                    # (track no, item no) -> (path, r, info)
    uses = {}                                      # source path -> [(first, end) media frames incl. handles]
    vprobe = {}
    for ti_, t in enumerate(tracks):
        if t['kind'] != 'video':
            continue
        for i, it in enumerate(aafmodel.resolve_edits(t['items'])):
            if it['kind'] != 'clip':
                continue
            r = aafmodel.resolve_source(it['clips'][0], None if it.get('native_rate') else (t.get('rate') or RATE))
            if not r or not aafmodel.file_url(r['mob']):
                continue
            path = polyplan.mac_path(aafmodel.file_url(r['mob']))
            if SRC is not None:
                lk = link_video_clip(SRC, r, it, t, ti_, tc)
                if lk[0] is not None:
                    path, r = lk
                    vprobe.setdefault(path, SRC._vprobe.get(local(path)) or probe_video(local(path)))
                else:
                    report.append({'track': t['name'] or 'V%d' % (sum(1 for u in tracks[:ti_ + 1] if u['kind'] == 'video')),
                                   'start': tc + it['r_start'], 'status': 'video_unlinked', 'notes': [lk[1]]})
            if path not in vprobe:
                if not os.path.exists(local(path)):
                    log('  missing video', path); vprobe[path] = None; continue
                vprobe[path] = probe_video(local(path))
            info = vprobe[path]
            if info is None:
                continue
            vclips[(ti_, i)] = (path, r, info)
            mf = info.get('fps') or FPS
            speed = 1.0
            if it.get('inner_len') and it.get('length') and not it.get('speed_map') and r.get('rate'):
                speed = (it['inner_len'] / float(r['rate'])) / (it['length'] / FPS)
            if it.get('speed_map'):
                speed = None                           # variable speed: keep the whole file
            s_tl = r['pos'] * FPS + it['trim_head']    # timeline frames from the start of the file
            h = args.video_handles * mf / FPS
            if speed is None:
                rng = (0, int(info.get('frames') or 0))
            else:
                e_tl = s_tl + it['r_length'] * abs(speed)
                rng = (max(0, int(math.floor(s_tl * mf / FPS - h))),
                       min(int(info.get('frames') or 10 ** 9), int(math.ceil(e_tl * mf / FPS + h))))
            uses.setdefault(path, []).append(rng)
    # pass 2 (only with --copy-video): one trimmed copy per stretch of a file that is used
    segments = {}                                  # source path -> [(first, end, mac path of the copy)]
    if args.copy_video:
        vdir = os.path.join(os.path.abspath(args.out), 'Video')
        for path, rngs in uses.items():
            segments[path] = make_video_segments(local(path), vprobe[path], rngs, vdir,
                                                 whole_only=args.mode == 'copyall')
    # pass 3: timeline items
    for ti_, t in enumerate(tracks):
        if t['kind'] != 'video':
            continue
        items = aafmodel.resolve_edits(t['items'])
        xml = []
        for i, it in enumerate(items):
            if it['kind'] == 'clip':
                if (ti_, i) not in vclips:
                    continue
                path, r, info = vclips[(ti_, i)]
                mf = info.get('fps') or FPS          # media frame rate (can differ from the timeline, e.g. 50p in 25p)
                use, first = path, 0
                for a_, b_, seg_path, seg_info in segments.get(path, []):
                    if a_ <= (r['pos'] * FPS + it['trim_head']) * mf / FPS + 1e-6 < b_:
                        use, first, info = seg_path, a_, seg_info
                        break
                if use not in vmedia:
                    iid, bid, mx = gen.mp_video_item(folder_id, os.path.dirname(use), os.path.basename(use), info,
                                                     fps=info.get('fps') or FPS)
                    media_xml.append(mx); bt_ids.append(bid)
                    vmedia[use] = (iid, info)
                iid, info = vmedia[use]
                r = dict(r, pos=r['pos'] - first / mf)    # position inside the (trimmed) file
                if it.get('inner_len') and it.get('length') and not it.get('speed_map') and r.get('rate'):
                    # real playback speed = source seconds used / timeline seconds. A Motion Control that only
                    # converts the frame rate (Avid 50p media in a 25p sequence) gives exactly 1.0.
                    it['speed'] = (it['inner_len'] / float(r['rate'])) / (it['length'] / FPS)
                # In counts timeline frames (seconds x sequence rate), also for media with another rate
                inn = int(round(r['pos'] * FPS)) + it['trim_head']
                tmap = None
                if it.get('speed') and abs(it['speed'] - 1.0) > 1e-6:
                    inn, tmap = gen.speed_timemap(r['pos'] * FPS, it['speed'],
                                                  int(round((info.get('frames') or 1) * FPS / mf)), FPS)
                rz = aafmodel.resize_params(it['ops'])
                eff_hex = gen.transform_effects(rz[0], rz[1], rz[2]) if rz else None
                c = dict(start=tc + it['r_start'], duration=it['r_length'], **{'in': inn},
                         timemap_hex=tmap, effects_hex=eff_hex,
                         name=info.get('mat_name') or info.get('reel') or os.path.basename(path), media_ref=iid,
                         media_start=gen.tc_to_frames(info['tc'], int(round(mf))) / mf, path=use, reel=info.get('reel'), fps=mf,
                         media_frames=int(info.get('frames') or 1), fields_hex=vfields(tc + it['r_start']),
                         preconform='00000100000030c20000010000003042')
                xml.append(gen.ti_video_clip(c))
            elif it['kind'] == 'transition':
                L = items[i - 1]['kind'] if i > 0 else None
                R = items[i + 1]['kind'] if i + 1 < len(items) else None
                cut, ln = it['cut'], it['length']
                if L == 'clip' and R == 'clip': pos, align = 2, (1 if cut == 0 else 3 if cut == ln else 2)
                elif R == 'clip': pos, align = 1, 1
                else: pos, align = 3, 3
                xml.append(gen.ti_transition(tc + it['start'], ln, align, pos, audio=False))
        video_tracks.append({'items_xml': xml})
    if not video_tracks:
        video_tracks = [{'items_xml': []}]

    # timeline resolution: the most common frame size among the video media (Avid media matches the project format)
    sizes = [(i.get('w'), i.get('h')) for _, i in vmedia.values() if i.get('w') and i.get('h')]
    resolution = max(set(sizes), key=sizes.count) if sizes else None
    if resolution:
        log('Resolutie: %dx%d' % resolution)
    drt_path = os.path.join(args.out, safe + '.drt')
    gen.build(T, seqname, video_tracks, audio_tracks, media_xml, bt_ids, drt_path, tc_start=tc, resolution=resolution,
              duration=max([s.segment.length or 0 for s in top.slots if getattr(s, 'segment', None) is not None and (s.segment.length or 0) < 10**8] or [0]))
    with open(os.path.join(args.out, 'aaf2drt_report.json'), 'w') as fh:
        json.dump(report, fh, indent=1)
    ok = sum(1 for r in report if r['status'] == 'ok')
    log('Done: %d audio clips, %d poly files, %d video files -> %s' % (ok, len(rendered), len(vmedia), drt_path))


if __name__ == '__main__':
    main()
