"""Is a re-download still the same track? Compare centrelines in metres.

score = the smaller of: share of the new line within TOL m of the original, and share of the original
within TOL m of the new line. 1.0 = unchanged, about 0.65 = one sector redesigned, under 0.2 = a new track.
"""
import math
import numpy as np

TOL = 30.0          # metres
THRESHOLD = 0.5     # at least half the lap must still match, both ways
N = 400             # points kept per line


def simplify(origin, pts):
    """origin {lat, lon} or None; pts [[x east, y south] in metres] -> stored form."""
    a = np.asarray(pts, float)[:, :2]
    if len(a) < 3: raise ValueError('too few points')
    seg = np.r_[0, np.cumsum(np.hypot(*np.diff(a, axis=0).T))]
    s = np.linspace(0, seg[-1], N)
    a = np.c_[np.interp(s, seg, a[:, 0]), np.interp(s, seg, a[:, 1])]
    if origin and origin.get('lat') is not None and origin.get('lon') is not None:
        lat0, lon0 = float(origin['lat']), float(origin['lon'])
        lat = lat0 - a[:, 1] / 110540.0
        lon = lon0 + a[:, 0] / (111320.0 * math.cos(math.radians(lat0)))
        return {'geo': True, 'pts': [[round(p, 6), round(q, 6)] for p, q in zip(lat, lon)]}
    return {'geo': False, 'pts': [[round(x, 2), round(y, 2)] for x, y in a]}


def _metres(line, lat_ref):
    p = np.asarray(line['pts'], float)
    if line.get('geo'):
        return np.c_[p[:, 1] * 111320.0 * math.cos(math.radians(lat_ref)), p[:, 0] * 110540.0]
    return np.c_[p[:, 0], -p[:, 1]]


def _share_near(A, B):
    """Share of points of A within TOL of the closed polyline B."""
    P, Q = B, np.roll(B, -1, axis=0)
    d = Q - P
    L2 = np.maximum((d ** 2).sum(1), 1e-9)
    t = np.clip((((A[:, None, :] - P[None]) * d[None]).sum(2)) / L2[None], 0, 1)
    proj = P[None] + t[..., None] * d[None]
    dist = np.sqrt(((A[:, None, :] - proj) ** 2).sum(2)).min(1)
    return float((dist <= TOL).mean())


def score(new, ref):
    if bool(new.get('geo')) != bool(ref.get('geo')):
        return 0.0
    lat_ref = ref['pts'][0][0] if ref.get('geo') else 0.0
    A, B = _metres(new, lat_ref), _metres(ref, lat_ref)
    return round(min(_share_near(A, B), _share_near(B, A)), 3)
