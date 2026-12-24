"""
Track Pack -> Assetto Corsa track, ready for ksEditor.

    python build_ac.py <track-pack.zip or folder> <out dir> [--folder name]

Needs Blender's bpy module plus numpy, scipy, shapely, cvxpy (CLARABEL) and Pillow.
Makes <out>/<folder>_source/<folder>.fbx (+ texture/ and the ksEditor settings file <folder>.fbx.ini)
and <out>/content/tracks/<folder>/ (ai lines, data, ui, map) - everything except the .kn5, which ksEditor saves.

Frames: the pack is x east, y south, z up. Blender is X east, Y north, Z up (Y = -y).
The FBX is written Y-up/forward -Z, so AC world = (x, z, y).
"""
import sys, os, json, math, zipfile, shutil, struct, base64, glob, argparse, tempfile
import numpy as np
from scipy.spatial import cKDTree
import shapely
from shapely.geometry import Polygon, box as sbox
from PIL import Image, ImageDraw

# ---------------------------------------------------------------- settings
GRID = 4.0            # ground mesh spacing (m)
FLAT = 1.0            # ground stays just under the road for this far beyond the edge (plus any kerb)
BLEND = 25.0          # then eases to the real terrain over this distance
SINK = 0.05           # ground below road level where they meet
AI_MARGIN = 1.0       # AI line keeps this far inside the track edges (centre of car)
MAT = {               # ksPerPixel settings. Ambient raised: the old default looked too dark in shade.
    'default': dict(ksAmbient=0.5, ksDiffuse=0.45, ksSpecular=0.0, ksSpecularEXP=1.0),
    'road':    dict(ksAmbient=0.5, ksDiffuse=0.45, ksSpecular=0.08, ksSpecularEXP=12.0),
    'pit':     dict(ksAmbient=0.5, ksDiffuse=0.45, ksSpecular=0.08, ksSpecularEXP=12.0),
}
SURFACES_EXTRA = {     # added to the pack's surfaces.ini
    'TARMAC': dict(FRICTION=0.97, DAMPING=0, WAV='', WAV_PITCH=0, FF_EFFECT='NULL', DIRT_ADDITIVE=0, IS_VALID_TRACK=0,
                   BLACK_FLAG_TIME=0, SIN_HEIGHT=0, SIN_LENGTH=0, IS_PITLANE=0, VIBRATION_GAIN=0, VIBRATION_LENGTH=0),
    'GRAVEL': dict(FRICTION=0.6, DAMPING=0.3, WAV='sand.wav', WAV_PITCH=0, FF_EFFECT='NULL', DIRT_ADDITIVE=1, IS_VALID_TRACK=0,
                   BLACK_FLAG_TIME=0, SIN_HEIGHT=0.04, SIN_LENGTH=0.4, IS_PITLANE=0, VIBRATION_GAIN=0, VIBRATION_LENGTH=0),
    'SAND': dict(FRICTION=0.55, DAMPING=0.4, WAV='sand.wav', WAV_PITCH=0, FF_EFFECT='NULL', DIRT_ADDITIVE=1, IS_VALID_TRACK=0,
                 BLACK_FLAG_TIME=0, SIN_HEIGHT=0.05, SIN_LENGTH=0.5, IS_PITLANE=0, VIBRATION_GAIN=0, VIBRATION_LENGTH=0),
}
FBX = False
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KERB_FIX = dict(VIBRATION_GAIN='0.3', VIBRATION_LENGTH='1.2')   # gentler kerb buzz on direct-drive wheels


# ---------------------------------------------------------------- input
def load_pack(src):
    if src.endswith('.zip'):
        d = tempfile.mkdtemp()
        zipfile.ZipFile(src).extractall(d)
        src = d
    tj = glob.glob(os.path.join(src, '**', 'track.json'), recursive=True)
    if not tj: sys.exit('No track.json in ' + src)
    root = os.path.dirname(tj[0])
    return json.load(open(tj[0])), root


def decode_terrain(t):
    if not t: return None
    raw = base64.b64decode(t['data']); vals = np.frombuffer(raw, dtype='<i2').astype(np.float64) * t.get('unit', 0.01)
    z = np.full(t['nx'] * t['ny'], np.nan); k = 0
    for j, i0, n in t['runs']:
        b = j * t['nx'] + i0; z[b:b + n] = vals[k:k + n]; k += n
    return dict(x0=t['x0'], y0=t['y0'], step=t['step'], nx=t['nx'], ny=t['ny'], z=z.reshape(t['ny'], t['nx']))


def terrain_at(G, x, y):
    fx = (x - G['x0']) / G['step']; fy = (y - G['y0']) / G['step']
    i = np.clip(np.floor(fx).astype(int), 0, G['nx'] - 2); j = np.clip(np.floor(fy).astype(int), 0, G['ny'] - 2)
    u = np.clip(fx - i, 0, 1); v = np.clip(fy - j, 0, 1); Z = G['z']
    a, b, c, d = Z[j, i], Z[j, i + 1], Z[j + 1, i], Z[j + 1, i + 1]
    w = np.stack([(1 - u) * (1 - v), u * (1 - v), (1 - u) * v, u * v]); vv = np.stack([a, b, c, d])
    ok = ~np.isnan(vv); w = np.where(ok, w, 0); vv = np.where(ok, vv, 0)
    s = w.sum(0); out = np.where(s > 1e-6, (w * vv).sum(0) / np.maximum(s, 1e-9), np.nan)
    return out


# ---------------------------------------------------------------- track model
class Track:
    def __init__(s, T):
        s.T = T
        C = np.array(T['centreline'], float)
        s.d, s.x, s.y, s.z, s.hl, s.hr, s.hx, s.hy = C.T[:8]
        cols = T.get('centrelineColumns') or []
        # camber: degrees, + = left of travel higher (0 for older packs)
        s.bank = np.radians(C[:, cols.index('bankDeg')]) if 'bankDeg' in cols else np.zeros(len(C))
        s.tb = np.tan(s.bank)
        s.L = T['length']; s.n = len(C)
        s.nl = np.stack([s.hy, -s.hx], 1)            # left of travel, in the pack frame (y south)
        s.P = np.stack([s.x, s.y], 1)
        s.kd = cKDTree(s.P)
        # kerb reach beyond each edge, per centreline sample
        s.kl = np.zeros(s.n); s.kr = np.zeros(s.n)
        for k in T.get('kerbs', []):
            w = sum(b['width'] + b.get('gap', 0) for b in k.get('bands', [])) or k.get('width', 1.5)
            a, b = k['from'], k['to']
            idx = np.where(((s.d - a) % s.L) <= ((b - a) % s.L))[0]
            arr = s.kl if k['side'] == 'left' else s.kr
            arr[idx] = np.maximum(arr[idx], w)
        # pit lane
        s.pit = None
        p = T.get('pit')
        if p and p.get('centreline'):
            PC = np.array(p['centreline'], float)
            s.pit = dict(d=PC[:, 0], x=PC[:, 1], y=PC[:, 2], z=PC[:, 3], hw=p['width'] / 2, raw=p)
            s.pit['kd'] = cKDTree(PC[:, 1:3])

    def at(s, dist):
        """centreline values at a distance (interpolated)"""
        dist = np.mod(dist, s.L)
        f = lambda a: np.interp(dist, s.d, a)
        hx, hy = f(s.hx), f(s.hy); m = np.hypot(hx, hy); hx, hy = hx / m, hy / m
        return dict(x=f(s.x), y=f(s.y), z=f(s.z), hl=f(s.hl), hr=f(s.hr), hx=hx, hy=hy, tb=f(s.tb))

    def surface_z(s, Q):
        """road surface height at points (nearest centreline sample, banked; flat beyond the edges)"""
        Q = np.asarray(Q, float)
        _, ii = s.kd.query(Q)
        lat = ((Q - s.P[ii]) * s.nl[ii]).sum(1)
        return s.z[ii] + np.clip(lat, -s.hr[ii], s.hl[ii]) * s.tb[ii], ii, lat

    def road_info(s, X, Y):
        """for points: (beyond-edge distance w, road z there, flat-zone width) using the nearest track or pit sample"""
        Q = np.stack([X, Y], 1)
        dd, ii = s.kd.query(Q)
        rel = Q - s.P[ii]
        lat = (rel * s.nl[ii]).sum(1)
        left = lat >= 0
        w = np.where(left, lat - s.hl[ii], -lat - s.hr[ii])
        zr = s.z[ii] + np.clip(lat, -s.hr[ii], s.hl[ii]) * s.tb[ii]     # edge height when banked
        flat = FLAT + np.where(left, s.kl[ii], s.kr[ii])
        if s.pit:
            pd, pi = s.pit['kd'].query(Q)
            pw = pd - s.pit['hw']
            # boxes side apron counts as pit surface too
            use = pw < w
            w = np.where(use, pw, w); zr = np.where(use, s.pit['z'][pi], zr); flat = np.where(use, FLAT + s.pit['raw']['boxDepth'], flat)
        return w, zr, flat


def ground_z(trk, G, X, Y):
    w, zr, flat = trk.road_info(X, Y)
    zt = terrain_at(G, X, Y) if G else np.full(len(X), np.nan)
    zt = np.where(np.isnan(zt), zr - SINK, zt)
    t = np.clip((w - flat) / BLEND, 0, 1); t = t * t * (3 - 2 * t)
    z = (zr - SINK) * (1 - t) + zt * t
    return z, w


# ---------------------------------------------------------------- racing line for the AI
def min_curvature_line(trk, step=2.0, margin=AI_MARGIN):
    import cvxpy as cp
    n = int(round(trk.L / step)); ds = trk.L / n
    A = trk.at(np.arange(n) * ds)
    P = np.stack([A['x'], A['y']], 1); N = np.stack([A['hy'], -A['hx']], 1)
    lo = -(A['hr'] - margin); hi = A['hl'] - margin
    a = cp.Variable(n)
    X = P[:, 0] + cp.multiply(N[:, 0], a); Y = P[:, 1] + cp.multiply(N[:, 1], a)
    idx = np.arange(n); im = (idx - 1) % n; ip = (idx + 1) % n
    d2x = X[ip] - 2 * X + X[im]; d2y = Y[ip] - 2 * Y + Y[im]
    obj = cp.Minimize(cp.sum_squares(d2x) + cp.sum_squares(d2y) + 1e-4 * cp.sum_squares(a[ip] - a))
    cp.Problem(obj, [a >= lo, a <= hi]).solve(solver='CLARABEL')
    off = np.array(a.value)
    L = P + N * off[:, None]
    return dict(pts=L, off=off, A=A, ds=ds)


def write_ai(path, pts3, sideL, sideR, closed=True):
    """fast_lane.ai v7: header, (x,y,z,length,id) per point in AC coords, then count + 18 floats per point."""
    n = len(pts3)
    seg = np.linalg.norm(np.diff(pts3, axis=0), axis=1)
    length = np.concatenate([[0], np.cumsum(seg)])
    with open(path, 'wb') as f:
        f.write(struct.pack('4i', 7, n, 0, 0))
        for i, (p, l) in enumerate(zip(pts3, length)):
            f.write(struct.pack('4fi', p[0], p[1], p[2], l, i))
        f.write(struct.pack('i', n))
        for i in range(n):
            rec = [0.0] * 18
            rec[5] = float(sideL[i]); rec[6] = float(sideR[i])
            f.write(struct.pack('18f', *rec))


def to_ac(x, y, z):
    return np.stack([x, z, y], 1)        # AC world: x east, y up, z = pack y (south)


# ---------------------------------------------------------------- textures
def make_textures(tdir):
    os.makedirs(tdir, exist_ok=True)
    rng = np.random.default_rng(7)
    def noise(base, amp, size=512, blur=1):
        a = rng.normal(0, amp, (size // 4, size // 4, 1))
        a = np.repeat(np.repeat(a, 4, 0), 4, 1) + rng.normal(0, amp * 0.6, (size, size, 1))
        return np.clip(np.array(base, float)[None, None, :] + a, 0, 255).astype(np.uint8)
    T = {}
    def save(name, arr):
        Image.fromarray(arr).save(os.path.join(tdir, name)); T[name.split('.')[0]] = name
    save('asphalt.png', noise((72, 72, 74), 9))
    save('pit.png', noise((84, 84, 86), 8))
    save('tarmac.png', noise((96, 96, 98), 9))
    save('grass.png', noise((86, 128, 64), 12))
    save('gravel.png', noise((196, 180, 140), 16))
    save('concrete.png', noise((170, 170, 166), 8))
    save('garage.png', noise((214, 214, 210), 6))
    save('white.png', np.full((64, 64, 3), 236, np.uint8))
    tyres = np.zeros((256, 256, 3), np.uint8) + 28
    im = Image.fromarray(tyres); dr = ImageDraw.Draw(im)
    for cx in range(32, 256, 64):
        for cy in range(32, 256, 64):
            dr.ellipse([cx - 30, cy - 30, cx + 30, cy + 30], outline=(60, 60, 62), width=5)
            dr.ellipse([cx - 12, cy - 12, cx + 12, cy + 12], fill=(12, 12, 12))
    save('tyres.png', np.array(im))
    def stripes(c1, c2, n=2, size=256):
        a = np.zeros((size, size, 3), np.uint8)
        for k in range(n):   # bands run across the image rows, so colours change along the kerb (v)
            a[k * size // n:(k + 1) * size // n, :] = c1 if k % 2 == 0 else c2
        return a
    save('kerb.png', stripes((200, 30, 28), (238, 238, 236)))
    save('rumble.png', stripes((158, 27, 20), (236, 236, 234), n=8))
    save('sausage.png', stripes((242, 194, 48), (30, 30, 30)))
    return T


# ---------------------------------------------------------------- geometry helpers (pack frame; converted at mesh creation)
def strip(left, right, zl, zr, u_len=8.0, v_width=None, closed=False):
    """quad strip between two polylines -> verts, faces, uvs (u along, v across)"""
    n = len(left)
    V = []; F = []; UV = []
    along = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff((left + right) / 2, axis=0), axis=1))])
    for i in range(n):
        V.append((left[i][0], left[i][1], zl[i])); V.append((right[i][0], right[i][1], zr[i]))
        wv = np.linalg.norm(right[i] - left[i]) if v_width is None else v_width
        UV.append([(0.0, along[i] / u_len), (wv / (v_width or 8.0) if v_width is None else 1.0, along[i] / u_len)])
    m = n if closed else n - 1
    for i in range(m):
        a, b = 2 * i, 2 * ((i + 1) % n)
        F.append((a, b, b + 1, a + 1))
    return np.array(V), F, UV


def tube_wall(pts, z, width, height, u_len=4.0):
    """a solid wall (box section) along a polyline; pts in pack frame, z = base heights"""
    pts = np.asarray(pts, float); n = len(pts)
    if n < 2: return None
    t = np.gradient(pts, axis=0); t /= np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-9)
    nl = np.stack([t[:, 1], -t[:, 0]], 1) * (width / 2)
    L = pts + nl; R = pts - nl
    along = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(pts, axis=0), axis=1))])
    V = []; UV = []; F = []
    for i in range(n):
        zb = z[i] - 0.15; zt = z[i] + height
        V += [(L[i][0], L[i][1], zb), (L[i][0], L[i][1], zt), (R[i][0], R[i][1], zt), (R[i][0], R[i][1], zb)]
    for i in range(n - 1):
        a = 4 * i; b = 4 * (i + 1)
        for k in range(3):
            F.append((a + k, b + k, b + k + 1, a + k + 1))
    F.append((0, 1, 2, 3)); e = 4 * (n - 1); F.append((e + 3, e + 2, e + 1, e))
    # uv per face corner is set later from positions (box-mapped)
    return np.array(V), F, along


def drape_polygon(poly, zfun, lift=0.03, cell=GRID):
    """triangulated polygon broken on a grid so it follows the ground"""
    poly = poly.buffer(0)
    if poly.is_empty: return None
    x0, y0, x1, y1 = poly.bounds
    V = []; F = []; vid = {}
    def vi(p):
        k = (round(p[0], 3), round(p[1], 3))
        if k not in vid: vid[k] = len(V); V.append(k)
        return vid[k]
    for gx in np.arange(math.floor(x0 / cell) * cell, x1, cell):
        for gy in np.arange(math.floor(y0 / cell) * cell, y1, cell):
            piece = poly.intersection(sbox(gx, gy, gx + cell, gy + cell))
            if piece.is_empty or piece.area < 1e-4: continue
            tris = shapely.constrained_delaunay_triangles(piece)
            for tri in getattr(tris, 'geoms', [tris]):
                if tri.is_empty or tri.area < 1e-5: continue
                c = list(tri.exterior.coords)[:3]
                # keep counter-clockwise in the pack frame -> faces up after Y flip handled at creation
                F.append(tuple(vi(p) for p in c))
    if not F: return None
    V = np.array(V, float)
    z = zfun(V[:, 0], V[:, 1]) + lift
    return np.column_stack([V, z]), F


# ---------------------------------------------------------------- build
def build(T, root, out, folder):
    trk = Track(T)
    G = decode_terrain(T.get('reference', {}).get('terrain'))
    src = os.path.join(out, folder + '_source'); tdir = os.path.join(src, 'texture')
    tf = os.path.join(out, 'content', 'tracks', folder)
    for d in (src, tdir, tf): os.makedirs(d, exist_ok=True)
    TX = make_textures(tdir)
    zfun = lambda X, Y: ground_z(trk, G, X, Y)[0]

    objs = []   # (name, verts(pack frame xyz), faces, uvs(per-loop list or None), material)

    def add(name, V, F, UV, mat):
        objs.append((name, np.asarray(V, float), F, UV, mat))

    # road, in ~100 m chunks
    A = trk.at(np.arange(0, trk.L, 1.0)); n = len(A['x'])
    P = np.stack([A['x'], A['y']], 1); N = np.stack([A['hy'], -A['hx']], 1)
    Lft = P + N * A['hl'][:, None]; Rgt = P - N * A['hr'][:, None]
    chunk = 100; k = 0
    for i0 in range(0, n, chunk):
        idx = [(i % n) for i in range(i0, min(i0 + chunk, n) + 1)]
        V, F, UV = strip(Lft[idx], Rgt[idx], A['z'][idx] + A['hl'][idx] * A['tb'][idx], A['z'][idx] - A['hr'][idx] * A['tb'][idx], u_len=8.0)
        k += 1; add(f'{k}ROAD', V, F, ('strip', UV), 'road')
    # white lines (visual only)
    wl = T.get('whiteLines') or {}
    lw = wl.get('width', 0.2)
    for side in ('left', 'right'):
        pl = np.array(wl.get(side) or [], float)
        if len(pl) < 2: continue
        zz = trk.surface_z(pl)[0] + 0.012
        t = np.gradient(pl, axis=0); t /= np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-9)
        nl = np.stack([t[:, 1], -t[:, 0]], 1) * (lw / 2)
        V, F, UV = strip(pl + nl, pl - nl, zz, zz, u_len=4.0, v_width=lw)
        add(f'LINE_{side}', V, F, ('strip', UV), 'lines')

    # kerbs
    kk = 0
    for kb in T.get('kerbs', []):
        for b in kb.get('bands', []):
            inner = np.array(b['inner'], float); outer = np.array(b['outer'], float)
            if len(inner) < 2 or len(inner) != len(outer): continue
            zb = trk.surface_z(inner)[0]
            typ = b['type']
            if typ == 'sausage':
                mid = (inner + outer) / 2
                V1, F1, U1 = strip(inner, mid, zb + 0.0, zb + 0.12, u_len=2.0, v_width=1.0)
                V2, F2, U2 = strip(mid, outer, zb + 0.12, zb + 0.0, u_len=2.0, v_width=1.0)
                F2 = [tuple(i + len(V1) for i in f) for f in F2]
                V = np.vstack([V1, V2]); F = F1 + F2; UV = U1 + U2
                mat = 'sausage'
            else:
                rise = {'standard': 0.04, 'wide': 0.015, 'rumble': 0.03}.get(typ, 0.03)
                V, F, UV = strip(inner, outer, zb + 0.005, zb + rise, u_len=2.0 if typ != 'rumble' else 2.0, v_width=1.0)
                mat = {'standard': 'kerb', 'wide': 'kerb', 'rumble': 'rumble'}.get(typ, 'kerb')
            kk += 1; add(f'{kk}KERB', V, F, ('strip', UV), mat)

    # pit lane and box apron
    if trk.pit:
        p = trk.pit
        PC = np.stack([p['x'], p['y']], 1)
        t = np.gradient(PC, axis=0); t /= np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-9)
        nl = np.stack([t[:, 1], -t[:, 0]], 1)
        zz = p['z'].copy()
        # where the pit lane runs onto the track, keep it just under the road
        dd, ii = trk.kd.query(PC)
        lat = ((PC - trk.P[ii]) * trk.nl[ii]).sum(1)
        on = np.abs(lat) < np.maximum(trk.hl[ii], trk.hr[ii]) + p['hw']
        zz = np.where(on, np.minimum(zz, trk.surface_z(PC)[0] - 0.015), zz)
        V, F, UV = strip(PC + nl * p['hw'], PC - nl * p['hw'], zz, zz, u_len=8.0)
        add('1PIT', V, F, ('strip', UV), 'pit')
        boxes = p['raw'].get('boxes') or []
        if boxes:
            BL, BD = p['raw']['boxLength'], p['raw']['boxDepth']
            Vs = []; Fs = []; Us = []
            for bx in boxes:
                c = np.array([bx['x'], bx['y']]); h = np.array(bx['heading']); sd = np.array(bx['side'])
                q = [c - h * BL / 2 - sd * BD / 2, c + h * BL / 2 - sd * BD / 2, c + h * BL / 2 + sd * BD / 2, c - h * BL / 2 + sd * BD / 2]
                b0 = len(Vs)
                for qq in q: Vs.append((qq[0], qq[1], bx['z'] - 0.01))
                Fs.append((b0, b0 + 1, b0 + 2, b0 + 3))
            add('2PIT', np.array(Vs), Fs, ('planar', 8.0), 'pit')
            # a garage behind each box, following the pit lane round any curve
            Vs = []; Fs = []
            for bx in boxes:
                c = np.array([bx['x'], bx['y']]); h = np.array(bx['heading']); sd = np.array(bx['side'])
                gc = c + sd * (BD / 2 + 7.0)
                r = tube_wall(np.array([gc - h * BL / 2, gc + h * BL / 2]), np.array([bx['z'], bx['z']]), 12.0, 5.0)
                if r:
                    b0 = len(Vs); Vs += [tuple(v) for v in r[0]]; Fs += [tuple(i + b0 for i in f) for f in r[1]]
            if Fs: add('1WALL_GARAGE', np.array(Vs), Fs, ('box', 4.0), 'garage')

    # surfaces drawn in the builder (tarmac, gravel, sand) and coloured barrier run-off
    # the default ground (Surroundings > Default ground in the builder); 'auto' and old packs are grass
    GDEF = (T.get('ground') or {}).get('default', 'grass')
    if GDEF not in ('grass', 'gravel', 'tarmac', 'sand'): GDEF = 'grass'
    SK = {'tarmac': ('TARMAC', 'tarmac'), 'gravel': ('GRAVEL', 'gravel'), 'sand': ('SAND', 'gravel'),
          'grass': ('GRASS', 'grass') if GDEF != 'grass' else None}
    SK[GDEF] = None   # same as the ground underneath: nothing to add
    sn = {}
    def surf(poly, kind):
        m = SK.get(kind)
        if not m: return
        r = drape_polygon(poly, zfun, lift=0.03)
        if not r: return
        key, mat = m; sn[key] = sn.get(key, 0) + 1
        add(f'{sn[key]}{key}', r[0], r[1], ('planar', 8.0), mat)
    for sh in T.get('shapes', []):
        if sh['role'] == 'surface' and sh.get('closed') and len(sh['pts']) >= 3:
            surf(Polygon(sh['pts']), sh.get('kind'))
    for b in T.get('barriers', []):
        if b.get('surface') not in (None, 'grass') and b.get('runoff'):
            surf(Polygon(b['runoff']), b['surface'])

    # barriers and walls
    WT = {'tyres': (1.0, 0.9, 'tyres'), 'armco': (0.25, 0.75, 'concrete'), 'concrete': (0.5, 1.0, 'concrete'), 'fence': (0.1, 2.5, 'concrete')}
    wk = 0
    def wall(pts, kind):
        nonlocal wk
        pts = np.asarray(pts, float)
        if len(pts) < 2: return
        # resample to <= 2 m so the wall follows the ground
        seg = np.linalg.norm(np.diff(pts, axis=0), axis=1); s = np.concatenate([[0], np.cumsum(seg)])
        m = max(2, int(math.ceil(s[-1] / 2.0)) + 1); ss = np.linspace(0, s[-1], m)
        pts = np.stack([np.interp(ss, s, pts[:, 0]), np.interp(ss, s, pts[:, 1])], 1)
        wdt, hgt, mat = WT.get(kind, WT['concrete'])
        z = zfun(pts[:, 0], pts[:, 1])
        r = tube_wall(pts, z, wdt, hgt)
        if r: wk += 1; add(f'{wk}WALL', r[0], r[1], ('box', 2.0), mat)
    for b in T.get('barriers', []):
        wall(b['line'], b['type'])
        if b.get('tyreLine'): wall(b['tyreLine'], 'tyres')
    for sh in T.get('shapes', []):
        if sh['role'] == 'wall': wall(sh['pts'] + ([sh['pts'][0]] if sh.get('closed') else []), sh.get('kind'))

    # ground: terrain grid, holes under the road, in chunks
    if G:
        gx0, gy0 = G['x0'], G['y0']; gx1 = gx0 + (G['nx'] - 1) * G['step']; gy1 = gy0 + (G['ny'] - 1) * G['step']
    else:
        gx0, gy0 = trk.x.min() - 300, trk.y.min() - 300; gx1, gy1 = trk.x.max() + 300, trk.y.max() + 300
    xs = np.arange(gx0, gx1 + 1e-6, GRID); ys = np.arange(gy0, gy1 + 1e-6, GRID)
    XX, YY = np.meshgrid(xs, ys)
    Z, W = ground_z(trk, G, XX.ravel(), YY.ravel()); Z = Z.reshape(XX.shape); W = W.reshape(XX.shape)
    ny, nx = XX.shape; CH = 60
    gk = 0
    for j0 in range(0, ny - 1, CH):
        for i0 in range(0, nx - 1, CH):
            j1 = min(j0 + CH, ny - 1); i1 = min(i0 + CH, nx - 1)
            V = []; F = []; idx = {}
            def vid(j, i):
                if (j, i) not in idx: idx[(j, i)] = len(V); V.append((XX[j, i], YY[j, i], Z[j, i]))
                return idx[(j, i)]
            for j in range(j0, j1):
                for i in range(i0, i1):
                    if max(W[j, i], W[j, i + 1], W[j + 1, i], W[j + 1, i + 1]) < -0.5: continue   # wholly under road
                    F.append((vid(j, i), vid(j + 1, i), vid(j + 1, i + 1), vid(j, i + 1)))
            if F:
                gk += 1
                if GDEF == 'grass': add(f'{gk}GRASS', np.array(V), F, ('planar', 8.0), 'grass')
                else: key, mat = {'tarmac': ('TARMAC', 'tarmac'), 'gravel': ('GRAVEL', 'gravel'), 'sand': ('SAND', 'gravel')}[GDEF]; add(f'{1000 + gk}{key}', np.array(V), F, ('planar', 8.0), mat)

    # AC markers
    E = []
    def heading_of(h):   # pack heading (x east, y south) -> Blender angle
        return math.atan2(-h[1], h[0])
    for g in T.get('grid', []):
        E.append((f"AC_START_{g['n'] - 1}", g['x'], g['y'], max(g['z'], float(trk.surface_z([[g['x'], g['y']]])[0][0])) + 0.3, heading_of(g['heading'])))
    if trk.pit:
        for b in trk.pit['raw'].get('boxes') or []:
            E.append((f"AC_PIT_{b['n'] - 1}", b['x'], b['y'], b['z'] + 0.3, heading_of(b['heading'])))
    st = T['start']['distance']
    h0 = trk.at(st - 150)
    E.append(('AC_HOTLAP_START_0', h0['x'], h0['y'], h0['z'] + 0.3, heading_of((h0['hx'], h0['hy']))))
    gates = [st, st + trk.L / 3, st + 2 * trk.L / 3]
    for gi, gd in enumerate(gates):
        a = trk.at(gd); nl = np.array([a['hy'], -a['hx']]); c = np.array([a['x'], a['y']])
        pl = c + nl * (a['hl'] + 2); pr = c - nl * (a['hr'] + 2)
        if gi == 0 and trk.pit:   # stretch the start/finish gate over the pit lane, so pit passes count
            pd, pi = trk.pit['kd'].query(c)
            if pd < 60:
                pp = np.array([trk.pit['x'][pi], trk.pit['y'][pi]]); lat = (pp - c) @ nl
                if lat > 0: pl = c + nl * (lat + trk.pit['hw'] + 2)
                else: pr = c - nl * (-lat + trk.pit['hw'] + 2)
        hd = heading_of((a['hx'], a['hy']))
        E.append((f'AC_TIME_{gi}_L', pl[0], pl[1], a['z'] + 0.5, hd))
        E.append((f'AC_TIME_{gi}_R', pr[0], pr[1], a['z'] + 0.5, hd))

    # AI lines
    os.makedirs(os.path.join(tf, 'ai'), exist_ok=True)
    rl = min_curvature_line(trk)
    pts = rl['pts']; A2 = rl['A']
    # start at the start line, ~1 m spacing
    seg = np.linalg.norm(np.diff(np.vstack([pts, pts[:1]]), axis=0), axis=1); s = np.concatenate([[0], np.cumsum(seg)])
    m = int(round(s[-1])); ss = np.linspace(0, s[-1], m, endpoint=False)
    closedP = np.vstack([pts, pts[:1]])
    lx = np.interp(ss, s, closedP[:, 0]); ly = np.interp(ss, s, closedP[:, 1])
    # station of each resampled point on the centreline, to get z and the distances to the edges
    dd, ii = trk.kd.query(np.stack([lx, ly], 1))
    lat = ((np.stack([lx, ly], 1) - trk.P[ii]) * trk.nl[ii]).sum(1)
    sideL = trk.hl[ii] - lat; sideR = trk.hr[ii] + lat
    lz = trk.z[ii] + np.clip(lat, -trk.hr[ii], trk.hl[ii]) * trk.tb[ii]
    sst = trk.d[ii]; first = int(np.argmin(np.mod(sst - st, trk.L)))
    order = np.r_[first:m, 0:first]
    write_ai(os.path.join(tf, 'ai', 'fast_lane.ai'), to_ac(lx[order], ly[order], lz[order]), sideL[order], sideR[order])
    ai_report = dict(points=int(m), maxOffset=float(np.abs(rl['off']).max()))
    if trk.pit:
        p = trk.pit
        pc = np.stack([p['x'], p['y']], 1)
        write_ai(os.path.join(tf, 'ai', 'pit_lane.ai'), to_ac(p['x'], p['y'], p['z']), np.full(len(pc), p['hw']), np.full(len(pc), p['hw']))

    # data, ui, map
    dsrc = os.path.join(root, 'data'); os.makedirs(os.path.join(tf, 'data'), exist_ok=True)
    surf_ini = open(os.path.join(dsrc, 'surfaces.ini')).read() if os.path.exists(os.path.join(dsrc, 'surfaces.ini')) else ''
    surf_ini = fix_surfaces(surf_ini)
    open(os.path.join(tf, 'data', 'surfaces.ini'), 'w').write(surf_ini)
    if os.path.exists(os.path.join(dsrc, 'map.ini')): shutil.copy(os.path.join(dsrc, 'map.ini'), os.path.join(tf, 'data', 'map.ini'))
    if os.path.exists(os.path.join(root, 'map.png')): shutil.copy(os.path.join(root, 'map.png'), os.path.join(tf, 'map.png'))
    os.makedirs(os.path.join(tf, 'ui'), exist_ok=True)
    if os.path.exists(os.path.join(root, 'ui', 'ui_track.json')): shutil.copy(os.path.join(root, 'ui', 'ui_track.json'), os.path.join(tf, 'ui', 'ui_track.json'))
    outline_png(trk, os.path.join(tf, 'ui', 'outline.png'))
    if os.path.exists(os.path.join(root, 'map.png')): shutil.copy(os.path.join(root, 'map.png'), os.path.join(tf, 'ui', 'preview.png'))

    write_track_kn5(objs, E, tdir, os.path.join(tf, folder + '.kn5'))
    if FBX:
        mats = make_blender(objs, E, TX, src, folder)
        write_persistence(os.path.join(src, folder + '.fbx.ini'), folder, mats, TX)
    else:
        shutil.rmtree(src, ignore_errors=True)
    return dict(objects=len(objs), empties=len(E), ai=ai_report, kerbs=kk, walls=wk, ground=gk)


# ---------------------------------------------------------------- .kn5 straight from the geometry (no ksEditor)
TEXFILE = {'road': 'asphalt.png', 'pit': 'pit.png', 'tarmac': 'tarmac.png', 'grass': 'grass.png', 'gravel': 'gravel.png',
           'kerb': 'kerb.png', 'rumble': 'rumble.png', 'sausage': 'sausage.png', 'lines': 'white.png', 'tyres': 'tyres.png',
           'concrete': 'concrete.png', 'garage': 'garage.png'}
SOLID = ('tyres', 'concrete', 'garage')       # box-like objects: flat faces, cast shadows


def ac_pt(V):
    return np.stack([V[:, 0], V[:, 2], V[:, 1]], 1)          # pack (x, y south, z up) -> AC (x, up, z = y south)


def marker_rotation(hd):
    """same orientation the FBX route gives (checked against ksEditor-imported empties): Y up, Z along travel"""
    a = hd + math.pi / 2
    Rz = np.array([[math.cos(a), -math.sin(a), 0], [math.sin(a), math.cos(a), 0], [0, 0, 1]])
    Rx = np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0]])          # 90 degrees about X
    C = np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]])            # Blender (x, y north, z) -> AC (x, z, -y)
    return C @ (Rz @ Rx)          # local axes keep their labels: Y up, Z forward (as the FBX route gives)


def write_track_kn5(objs, E, tdir, path):
    from kn5 import Mesh, Marker, write_kn5
    used = []
    for _, _, _, _, mat in objs:
        if mat not in used: used.append(mat)
    texs = [(TEXFILE[m], open(os.path.join(tdir, TEXFILE[m]), 'rb').read()) for m in used]
    mats = []
    for m in used:
        v = dict(MAT.get(m, MAT['default'])); v['ksEmissive'] = (0.0, 0.0, 0.0); v['ksAlphaRef'] = 0.0
        mats.append(dict(name=m, shader='ksPerPixel', props=v, textures={'txDiffuse': TEXFILE[m]}))
    meshes = []
    for name, V, F, UVspec, mat in objs:
        P = ac_pt(V)                                   # AC positions per original vertex
        solid = mat in SOLID
        kind = UVspec[0]
        if kind == 'strip':
            UVv = np.array([uv for pair in UVspec[1] for uv in pair], float)
        elif kind == 'planar':
            UVv = V[:, :2] / UVspec[1]
        else:
            UVv = None
        tris = []                                      # (a, b, c, face id)
        for fi, f in enumerate(F):
            for k in range(1, len(f) - 1): tris.append((f[0], f[k], f[k + 1], fi))
        tris = np.array(tris)
        a, b, c = P[tris[:, 0]], P[tris[:, 1]], P[tris[:, 2]]
        fn = np.cross(b - a, c - a)
        if solid:      # outward: away from the middle of the wall section each face belongs to
            sec = tris[:, :3] // 4
            ref = np.array([P[4 * lo: 4 * lo + 8].mean(0) if 4 * lo + 8 <= len(P) else P[4 * lo:4 * lo + 4].mean(0)
                            for lo in sec.min(1)])
            out = (a + b + c) / 3 - ref
            flip = (fn * out).sum(1) < 0
        else:          # ground-like: face up
            flip = fn[:, 1] < 0
        tris[flip, 1], tris[flip, 2] = tris[flip, 2].copy(), tris[flip, 1].copy()
        a, b, c = P[tris[:, 0]], P[tris[:, 1]], P[tris[:, 2]]
        fn = np.cross(b - a, c - a); fl = np.linalg.norm(fn, axis=1, keepdims=True); keep = fl[:, 0] > 1e-10
        tris = tris[keep]; fn = fn[keep] / fl[keep]
        if solid:      # one vertex per corner, flat normals, box-mapped UVs
            corners = tris[:, :3].ravel()
            pos = P[corners]; nrm = np.repeat(fn, 3, 0)
            ax = np.abs(nrm); sz = UVspec[1] if kind == 'box' else 2.0
            uv = np.where((ax[:, 1] > 0.7)[:, None], pos[:, [0, 2]],
                          np.where((ax[:, 0] > ax[:, 2])[:, None], pos[:, [2, 1]], pos[:, [0, 1]])) / sz
            idx = np.arange(len(pos))
        else:          # shared vertices, smooth normals
            nrm = np.zeros_like(P)
            for k in range(3): np.add.at(nrm, tris[:, k], fn)
            nrm /= np.maximum(np.linalg.norm(nrm, axis=1, keepdims=True), 1e-9)
            pos = P; uv = UVv; idx = tris[:, :3].ravel()
        uv = np.stack([uv[:, 0], -uv[:, 1]], 1)        # DirectX texture origin
        meshes.append(Mesh(name, pos, nrm, uv, idx, used.index(mat), cast_shadows=solid))
    markers = []
    for name, x, y, z, hd in E:
        R = marker_rotation(hd)
        markers.append(Marker(name, [x, z, y], R))
    write_kn5(path, texs, mats, meshes, markers)


def fix_surfaces(txt):
    import re
    blocks = re.split(r'(?=^\[SURFACE_\d+\])', txt, flags=re.M)
    out = []; keys = set()
    for b in blocks:
        if not b.strip(): continue
        m = re.search(r'^KEY=(\w+)', b, re.M)
        if m:
            keys.add(m.group(1))
            if m.group(1) == 'KERB':
                for k, v in KERB_FIX.items(): b = re.sub(rf'^{k}=.*$', f'{k}={v}', b, flags=re.M)
        out.append(b.strip() + '\n')
    n = len(out)
    for key, vals in SURFACES_EXTRA.items():
        if key in keys: continue
        out.append(f'[SURFACE_{n}]\nKEY={key}\n' + ''.join(f'{k}={v}\n' for k, v in vals.items())); n += 1
    return '\n'.join(out)


def outline_png(trk, path):
    S = 1024; x, y = trk.x, trk.y; pad = 40
    sc = (S - 2 * pad) / max(x.max() - x.min(), y.max() - y.min())
    pts = [((xx - x.min()) * sc + pad, (yy - y.min()) * sc + pad) for xx, yy in zip(x[::3], y[::3])]
    im = Image.new('RGBA', (S, S), (0, 0, 0, 0)); dr = ImageDraw.Draw(im)
    dr.line(pts + pts[:1], fill=(255, 255, 255, 255), width=10, joint='curve')
    im.save(path)


# ---------------------------------------------------------------- Blender scene + FBX
def make_blender(objs, empties, TX, src, folder):
    import bpy
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene; sc.unit_settings.system = 'METRIC'; sc.unit_settings.scale_length = 1.0
    col = sc.collection
    mats = {}
    texfile = {'road': 'asphalt.png', 'pit': 'pit.png', 'tarmac': 'tarmac.png', 'grass': 'grass.png', 'gravel': 'gravel.png',
               'kerb': 'kerb.png', 'rumble': 'rumble.png', 'sausage': 'sausage.png', 'lines': 'white.png', 'tyres': 'tyres.png',
               'concrete': 'concrete.png', 'garage': 'garage.png'}
    def material(name):
        if name in mats: return mats[name]
        m = bpy.data.materials.new(name); m.use_nodes = True
        nt = m.node_tree; bsdf = nt.nodes.get('Principled BSDF')
        img = bpy.data.images.load(os.path.join(src, 'texture', texfile[name]))
        tex = nt.nodes.new('ShaderNodeTexImage'); tex.image = img
        nt.links.new(tex.outputs['Color'], bsdf.inputs['Base Color'])
        mats[name] = m; return m
    for name, V, F, UVspec, mat in objs:
        verts = [(v[0], -v[1], v[2]) for v in V]       # pack y south -> Blender Y north
        faces = [tuple(reversed(f)) for f in F]        # the Y flip mirrors winding; flip back so faces point up/out
        me = bpy.data.meshes.new(name); me.from_pydata(verts, [], faces); me.update()
        # make every face point up (ground-like) or outward (walls): recalc normals
        import bmesh
        bm = bmesh.new(); bm.from_mesh(me)
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        if not name.endswith('WALL') and 'WALL' not in name:
            for f in bm.faces:
                if f.normal.z < 0: f.normal_flip()
        uvl = bm.loops.layers.uv.new('UVMap')
        kind = UVspec[0]
        for f in bm.faces:
            for lp in f.loops:
                co = lp.vert.co
                if kind == 'box':
                    sz = UVspec[1]; nrm = f.normal
                    if abs(nrm.z) > 0.7: lp[uvl].uv = (co.x / sz, co.y / sz)
                    elif abs(nrm.x) > abs(nrm.y): lp[uvl].uv = (co.y / sz, co.z / sz)
                    else: lp[uvl].uv = (co.x / sz, co.z / sz)
                elif kind == 'planar':
                    sz = UVspec[1]; lp[uvl].uv = (co.x / sz, co.y / sz)
        if kind == 'strip':
            uvs = UVspec[1]   # per vertex pair: [(u_left, v), (u_right, v)]
            flat = [uv for pair in uvs for uv in pair]
            for f in bm.faces:
                for lp in f.loops:
                    u, v = flat[lp.vert.index]; lp[uvl].uv = (u, v)
        bm.to_mesh(me); bm.free()
        ob = bpy.data.objects.new(name, me); ob.data.materials.append(material(mat))
        col.objects.link(ob)
    for name, x, y, z, hd in empties:
        e = bpy.data.objects.new(name, None); e.empty_display_type = 'ARROWS'; e.empty_display_size = 2
        e.location = (x, -y, z)
        e.rotation_euler = (math.pi / 2, 0, hd + math.pi / 2)   # AC: Y up, Z along travel
        col.objects.link(e)
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(src, folder + '.blend'))
    bpy.ops.export_scene.fbx(filepath=os.path.join(src, folder + '.fbx'), use_selection=False, object_types={'MESH', 'EMPTY'},
                             axis_forward='-Z', axis_up='Y', global_scale=1.0, apply_unit_scale=True, apply_scale_options='FBX_SCALE_ALL',
                             mesh_smooth_type='FACE', path_mode='STRIP', embed_textures=False, use_mesh_modifiers=True, add_leaf_bones=False)
    return {k: texfile[k] for k in mats}


def write_persistence(path, folder, mats, TX):
    """ksEditor loads <name>.fbx.ini automatically when it imports <name>.fbx: shaders and their settings for every material."""
    L = []
    L.append('[HEADER]\nVERSION=3\n')
    L.append(f'[MATERIAL_LIST]\nCOUNT={len(mats)}\n')
    for i, (m, tex) in enumerate(mats.items()):
        v = MAT.get(m, MAT['default'])
        L.append(f'[MATERIAL_{i}]\nNAME={m}\nSHADER=ksPerPixel\nALPHABLEND=0\nALPHATEST=0\nDEPTHMODE=0\nVARCOUNT={len(v)}')
        for j, (k, val) in enumerate(v.items()):
            L.append(f'VAR_{j}_NAME={k}\nVAR_{j}_FLOAT1={val}\nVAR_{j}_FLOAT2=0,0\nVAR_{j}_FLOAT3=0,0,0\nVAR_{j}_FLOAT4=0,0,0,0')
        L.append(f'RESCOUNT=1\nRES_0_NAME=txDiffuse\nRES_0_SLOT=0\nRES_0_TEXTURE={tex}\n')
    open(path, 'w').write('\n'.join(L))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('pack'); ap.add_argument('out'); ap.add_argument('--folder')
    ap.add_argument('--fbx', action='store_true', help='also write the FBX + ksEditor files')
    a = ap.parse_args()
    FBX = a.fbx
    T, root = load_pack(a.pack)
    folder = a.folder or os.path.basename(root).replace('-', '_')
    rep = build(T, root, os.path.abspath(a.out), folder)
    print(json.dumps(rep))
