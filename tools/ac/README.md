# Track Pack → Assetto Corsa

`build_ac.py` turns a Track Pack (the builder's **Download → Track Pack**) into everything ksEditor needs. That covers:
- the FBX, its textures and a ksEditor settings file (`.fbx.ini`);
- the track folder: AI lines, surfaces, map and UI.

```
python build_ac.py whilton-mill-f1.zip out --folder whilton_mill_f1
```

You need Blender's `bpy` module (Python 3.11) plus numpy, scipy, shapely, cvxpy (with CLARABEL) and Pillow:

```
uv venv -p 3.11 bvenv && uv pip install -p bvenv/bin/python bpy numpy scipy shapely cvxpy clarabel pillow
```

## What it builds

- **Road:** 100 m chunks (`nROAD`), plus white lines.
- **Kerbs:** every band (`nKERB`). Sausage kerbs are raised.
- **Pit lane and boxes:** `1PIT` and `2PIT`, with a garage behind each box.
- **Ground:** built from the pack's terrain (`nGRASS`). It eases down to just under the road and kerbs.
- **Other surfaces:** drawn tarmac, gravel and sand areas (`nTARMAC`, `nGRAVEL`, `nSAND`), draped over the ground.
- **Walls:** barriers and walls (`nWALL`). Tyre walls are 0.9 m tall.
- **Markers:**
  - `AC_START_n`, `AC_PIT_n` and `AC_HOTLAP_START_0`. These face along the direction of travel, with Y up and Z forward.
  - Timing gates `AC_TIME_0..2_L/R`. The start/finish gate spans the pit lane.
- **AI lines:**
  - `ai/fast_lane.ai`: a minimum-curvature racing line, 1 m inside the edges, starting at the start line.
  - `ai/pit_lane.ai`.
- **Materials:** every material is set to `ksPerPixel` with ksAmbient 0.5, the fix for tracks that looked too dark.
- **Kerb feel:** vibration gain 0.3 and length 1.2.

The one manual step is opening the FBX in ksEditor and choosing **Save Track (kn5)**.
