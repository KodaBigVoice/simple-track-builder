"""
Write Assetto Corsa .kn5 files directly (no ksEditor, no Blender).

Layout (format version 5):
  b"sc6969", uint32 version
  textures:  int32 count, then per texture: int32 active, string name, blob data (PNG or DDS)
  materials: int32 count, then per material: string name, string shader, uint8 alpha blend, bool alpha test,
             int32 depth mode, uint32 n props (string name, float a, 2f b, 3f c, 4f d),
             uint32 n samplers (string sampler, uint32 slot, string texture)
  nodes:     recursive tree. Node:  uint32 class 1, string name, uint32 children, bool active, 16f matrix (column-major)
                             Mesh:  uint32 class 2, string name, uint32 0, bool active, bool cast shadows, bool visible,
                                    bool transparent, uint32 n verts, per vert 3f pos 3f normal 2f uv 3f tangent,
                                    uint32 n indices, uint16 indices, uint32 material, uint32 layer, float lod in,
                                    float lod out, 3f sphere centre, float sphere radius, bool renderable
Strings are uint32 length + UTF-8 bytes. Little-endian throughout.
Coordinates are AC world: x east, y up, z = track-frame y (south).
"""
import struct
import numpy as np

MAX_VERTS = 65535


class _W:
    def __init__(s, f): s.f = f
    def u32(s, v): s.f.write(struct.pack('<I', v))
    def i32(s, v): s.f.write(struct.pack('<i', v))
    def u8(s, v): s.f.write(struct.pack('<B', v))
    def b(s, v): s.f.write(struct.pack('<?', bool(v)))
    def f32(s, *v): s.f.write(struct.pack('<%df' % len(v), *v))
    def str(s, t):
        d = t.encode('utf-8'); s.u32(len(d)); s.f.write(d)
    def blob(s, d): s.u32(len(d)); s.f.write(d)


class Mesh:
    """one drawable/physical mesh: AC-space arrays. pos (n,3), nrm (n,3), uv (n,2), idx (m,) triangles"""
    def __init__(s, name, pos, nrm, uv, idx, material, cast_shadows=True, visible=True, transparent=False, renderable=True,
                 layer=0, lod_in=0.0, lod_out=0.0):
        s.name = name; s.pos = np.asarray(pos, np.float32); s.nrm = np.asarray(nrm, np.float32); s.uv = np.asarray(uv, np.float32)
        s.idx = np.asarray(idx, np.int64); s.material = material
        s.cast_shadows = cast_shadows; s.visible = visible; s.transparent = transparent; s.renderable = renderable
        s.layer = layer; s.lod_in = lod_in; s.lod_out = lod_out


class Marker:
    """an empty (AC_START_0 etc.): AC-space position and 3x3 rotation (columns = local x, y, z axes)"""
    def __init__(s, name, pos, rot):
        s.name = name; s.pos = np.asarray(pos, float); s.rot = np.asarray(rot, float)


def tangents(pos, nrm, uv, idx):
    """per-vertex tangents from UVs (good enough for ksPerPixel, which ignores them)"""
    t = np.zeros_like(pos)
    tri = idx.reshape(-1, 3)
    p0, p1, p2 = pos[tri[:, 0]], pos[tri[:, 1]], pos[tri[:, 2]]
    w0, w1, w2 = uv[tri[:, 0]], uv[tri[:, 1]], uv[tri[:, 2]]
    e1, e2 = p1 - p0, p2 - p0; d1, d2 = w1 - w0, w2 - w0
    r = d1[:, 0] * d2[:, 1] - d2[:, 0] * d1[:, 1]
    r = np.where(np.abs(r) < 1e-12, 1e-12, r)
    tt = (e1 * d2[:, 1:2] - e2 * d1[:, 1:2]) / r[:, None]
    for k in range(3): np.add.at(t, tri[:, k], tt)
    t -= nrm * (t * nrm).sum(1, keepdims=True)
    n = np.linalg.norm(t, axis=1, keepdims=True)
    fallback = np.cross(nrm, np.array([0, 0, 1.0]))
    t = np.where(n > 1e-8, t / np.maximum(n, 1e-8), fallback)
    return t.astype(np.float32)


def split_for_limit(m):
    """break a mesh into pieces under the 16-bit index limit"""
    if len(m.pos) <= MAX_VERTS: return [m]
    tri = m.idx.reshape(-1, 3); out = []; start = 0
    while start < len(tri):
        used = {}; chunk = []
        for t in tri[start:]:
            new = [v for v in t if v not in used]
            if len(used) + len(new) > MAX_VERTS: break
            for v in new: used[v] = len(used)
            chunk.append([used[v] for v in t]); start += 1
        order = np.array(sorted(used, key=used.get))
        out.append(Mesh(m.name, m.pos[order], m.nrm[order], m.uv[order], np.array(chunk).ravel(), m.material,
                        m.cast_shadows, m.visible, m.transparent, m.renderable, m.layer, m.lod_in, m.lod_out))
    return out


def write_kn5(path, textures, materials, meshes, markers):
    """
    textures:  list of (name, bytes)                      e.g. ('asphalt.png', b'\\x89PNG...')
    materials: list of dict(name, shader, props={name: float or tuple}, textures={sampler: texture name},
               alpha_blend=0, alpha_test=False, depth_mode=0)
    meshes:    list of Mesh (material = index into materials)
    markers:   list of Marker
    """
    parts = [p for m in meshes for p in split_for_limit(m)]
    with open(path, 'wb') as f:
        w = _W(f)
        f.write(b'sc6969'); w.u32(5)
        w.i32(len(textures))
        for name, data in textures:
            w.i32(1); w.str(name); w.blob(data)
        w.i32(len(materials))
        for m in materials:
            w.str(m['name']); w.str(m.get('shader', 'ksPerPixel'))
            w.u8(m.get('alpha_blend', 0)); w.b(m.get('alpha_test', False)); w.i32(m.get('depth_mode', 0))
            props = m.get('props', {})
            w.u32(len(props))
            for pn, val in props.items():
                v = list(val) if isinstance(val, (tuple, list)) else [val]
                a = v[0] if len(v) == 1 else 0.0
                b2 = (v + [0, 0])[:2] if len(v) == 2 else [0, 0]
                c3 = (v + [0, 0, 0])[:3] if len(v) == 3 else [0, 0, 0]
                d4 = (v + [0, 0, 0, 0])[:4] if len(v) == 4 else [0, 0, 0, 0]
                w.str(pn); w.f32(a); w.f32(*b2); w.f32(*c3); w.f32(*d4)
            tex = m.get('textures', {})
            w.u32(len(tex))
            for slot, (sampler, tname) in enumerate(tex.items()):
                w.str(sampler); w.u32(slot); w.str(tname)
        # root node, every mesh and marker as a direct child
        w.u32(1); w.str('root'); w.u32(len(parts) + len(markers)); w.b(True); w.f32(*np.eye(4, dtype=np.float32).T.ravel())
        for m in parts:
            n = len(m.pos)
            tg = tangents(m.pos, m.nrm, m.uv, m.idx)
            w.u32(2); w.str(m.name); w.u32(0); w.b(True)
            w.b(m.cast_shadows); w.b(m.visible); w.b(m.transparent)
            w.u32(n)
            vert = np.concatenate([m.pos, m.nrm, m.uv, tg], axis=1).astype('<f4')
            f.write(vert.tobytes())
            w.u32(len(m.idx)); f.write(m.idx.astype('<u2').tobytes())
            w.u32(m.material); w.u32(m.layer); w.f32(m.lod_in); w.f32(m.lod_out)
            lo, hi = m.pos.min(0), m.pos.max(0); c = (lo + hi) / 2
            w.f32(*c); w.f32(float(np.linalg.norm(m.pos - c, axis=1).max()))
            w.b(m.renderable)
        for mk in markers:
            M = np.eye(4); M[:3, :3] = mk.rot; M[:3, 3] = mk.pos
            w.u32(1); w.str(mk.name); w.u32(0); w.b(True); w.f32(*M.T.ravel())   # column-major


def read_kn5(path):
    """independent reader, used to check what was written: returns textures, materials, a flat node list"""
    d = open(path, 'rb').read(); o = [0]
    def take(fmt):
        v = struct.unpack_from('<' + fmt, d, o[0]); o[0] += struct.calcsize('<' + fmt); return v
    def s():
        n, = take('I'); t = d[o[0]:o[0] + n].decode('utf-8'); o[0] += n; return t
    assert d[:6] == b'sc6969', 'bad header'; o[0] = 6
    ver, = take('I')
    tex = []
    for _ in range(take('i')[0]):
        take('i'); name = s(); n, = take('I'); tex.append((name, d[o[0]:o[0] + 8])); o[0] += n
    mats = []
    for _ in range(take('i')[0]):
        name = s(); shader = s(); take('B'); take('?'); take('i'); props = {}
        for _ in range(take('I')[0]):
            pn = s(); props[pn] = take('f2f3f4f')
        samp = {}
        for _ in range(take('I')[0]):
            sn = s(); take('I'); samp[sn] = s()
        mats.append(dict(name=name, shader=shader, props=props, textures=samp))
    nodes = []
    def node():
        cls, = take('I'); name = s()
        if cls == 1:
            nc, = take('I'); take('?'); M = np.array(take('16f')).reshape(4, 4).T
            nodes.append(dict(cls='node', name=name, matrix=M, children=nc))
            for _ in range(nc): node()
        elif cls == 2:
            take('I'); take('?'); cs, vis, tr = take('???'); n, = take('I')
            V = np.frombuffer(d, '<f4', n * 11, o[0]).reshape(n, 11); o[0] += n * 44
            ni, = take('I'); I = np.frombuffer(d, '<u2', ni, o[0]); o[0] += ni * 2
            mat, layer = take('II'); take('ff'); take('3f'); take('f'); take('?')
            assert I.max() < n, 'index out of range in ' + name
            nodes.append(dict(cls='mesh', name=name, verts=V, idx=I, material=mat))
        else:
            raise ValueError('unknown node class %d' % cls)
    node()
    assert o[0] == len(d), 'trailing bytes: %d' % (len(d) - o[0])
    return dict(version=ver, textures=tex, materials=mats, nodes=nodes)
