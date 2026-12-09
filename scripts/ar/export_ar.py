#!/usr/bin/env python3
"""Export 3D models (.glb) for the AR page ar.html from the data already in the repository.

Input:  template/site/wolken-data.js   electron density and electrostatic potential (9 molecules)
        template/site/vsepr-data.js    localized electron pairs (CH4, NH3, H2O)
Output: ar/<Key>-wolke.glb   atoms + transparent electron cloud, coloured by the potential
        ar/<Key>-paare.glb   atoms + bond pairs (blue) and lone pairs (pink)

No new quantum chemistry is needed: the grids are the same ones the pages elektronenwolken.html
and vsepr.html draw. This script only turns them into triangle meshes (marching cubes) and
writes binary glTF. Needs numpy, scipy, scikit-image and Pillow.

Colours: no vertex colours. Apple's AR Quick Look ignores them (model-viewer builds a USDZ from the scene
for it), so the models would turn white on iPhone and iPad. Instead the electron cloud carries a small
colour-ramp texture (potential -> colour, with the transparency in its alpha channel), and atoms, bonds
and electron pairs are separate meshes with a plain material colour each. Both survive the USDZ export.

Units: glTF uses metres. SCALE = 0.06 m per Ångström, so a water molecule's cloud is about 25 cm
wide on the desk. The scale is only a display size, not the real size (1 Å = 1e-10 m).

Usage:  python3 scripts/ar/export_ar.py [--out ar] [--only H2O,CH4]
"""
import argparse, base64, gzip, io, json, math, os, struct
import numpy as np
from scipy.ndimage import map_coordinates, zoom
from skimage.measure import marching_cubes

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
SITE = os.path.join(ROOT, "template", "site")

SCALE = 0.06                  # metres per Å (display size)
ISO_RHO = 0.002               # density surface of the cloud, e/bohr³ (same default as elektronenwolken.html)
ISO_PAIR = 0.13               # orbital value of the electron-pair surface (same as vsepr.html)
UPSAMPLE = 2                  # the web grids are coarse (0.16 Å); smooth them before the surface is made
CLOUD_ALPHA = 0.55
PAIR_ALPHA = 0.40

hexrgb = lambda h: tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
EL = {"H": ("#eef2f8", 0.25), "C": ("#8d97a8", 0.36), "N": ("#5b7cfa", 0.36), "O": ("#ef4444", 0.35), "Cl": ("#3fbf5f", 0.45)}
COV = {"H": 0.31, "C": 0.76, "N": 0.71, "O": 0.66, "Cl": 1.02}
ESP_STOPS = np.array([hexrgb(h) for h in ["#d7301f", "#f46d43", "#fee034", "#74add1", "#2c5fb8"]])   # δ− red … δ+ blue
PAIRCOL = {"bond": hexrgb("#6ea8ff"), "lone": hexrgb("#ff7eb6")}


def load_js(name, var):
    text = open(os.path.join(SITE, name), encoding="utf-8").read()
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def unpack(b64, dtype):
    return np.frombuffer(gzip.decompress(base64.b64decode(b64)), dtype=dtype)


def esp_color(v):
    """v in [-1, 1] -> rgb, same colour ramp as the page."""
    t = (np.clip(v, -1, 1) + 1) / 2 * 4
    i = np.minimum(np.floor(t).astype(int), 3)
    f = (t - i)[:, None]
    return ESP_STOPS[i] * (1 - f) + ESP_STOPS[i + 1] * f


def srgb_to_linear(c):
    """glTF colour factors are linear; the hex colours of the pages are sRGB."""
    return tuple(((v + 0.055) / 1.055) ** 2.4 if v > 0.04045 else v / 12.92 for v in c)


RAMP_W = 256


def ramp_uv(e):
    """Potential in [-1, 1] -> u coordinate on the colour-ramp texture (texel centres)."""
    u = ((np.clip(e, -1, 1) + 1) / 2 * (RAMP_W - 1) + 0.5) / RAMP_W
    return np.stack([u, np.full_like(u, 0.5)], 1)


def ramp_png():
    """RGBA colour ramp (256 x 4), the same colours as the page; alpha carries the cloud transparency."""
    from PIL import Image
    rgb = esp_color(np.linspace(-1, 1, RAMP_W))
    img = np.zeros((4, RAMP_W, 4), np.uint8)
    img[:, :, :3] = np.round(rgb * 255)
    img[:, :, 3] = round(CLOUD_ALPHA * 255)
    buf = io.BytesIO(); Image.fromarray(img, "RGBA").save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- simple meshes

def uv_sphere(c, r, col, lat=14, lon=22):
    th = np.linspace(0, np.pi, lat + 1)[:, None]
    ph = np.linspace(0, 2 * np.pi, lon + 1)[None, :]
    n = np.stack([np.sin(th) * np.cos(ph), np.cos(th) * np.ones_like(ph), np.sin(th) * np.sin(ph)], -1).reshape(-1, 3)
    idx = []
    for a in range(lat):
        for b in range(lon):
            i0 = a * (lon + 1) + b; i1 = i0 + lon + 1
            idx += [i0, i1 + 1, i1, i0, i0 + 1, i1 + 1]
    return np.asarray(c) + r * n, n, np.tile(col, (len(n), 1)), np.array(idx, np.uint32).reshape(-1, 3)


def cylinder(a, b, r, col, sides=14):
    a, b = np.asarray(a, float), np.asarray(b, float)
    d = b - a; L = np.linalg.norm(d); u = d / L
    t = np.array([1.0, 0, 0]) if abs(u[0]) < 0.9 else np.array([0, 1.0, 0])
    v1 = np.cross(u, t); v1 /= np.linalg.norm(v1); v2 = np.cross(u, v1)
    ph = np.linspace(0, 2 * np.pi, sides + 1)[:, None]
    n = np.cos(ph) * v1 + np.sin(ph) * v2
    pos = np.concatenate([a + r * n, b + r * n]); nor = np.concatenate([n, n])
    idx = []
    for k in range(sides):
        idx += [k, sides + 1 + k + 1, sides + 1 + k, k, k + 1, sides + 1 + k + 1]
    return pos, nor, np.tile(col, (len(pos), 1)), np.array(idx, np.uint32).reshape(-1, 3)


def merge(parts):
    pos, nor, col, idx, off = [], [], [], [], 0
    for p, n, c, i in parts:
        pos.append(p); nor.append(n); col.append(c); idx.append(i + off); off += len(p)
    return np.concatenate(pos), np.concatenate(nor), np.concatenate(col), np.concatenate(idx)


def atoms_and_bonds(atoms):
    """Returns {hex colour: merged mesh}: one mesh per element colour (bond halves in the colour of their atom)."""
    groups = {}
    def put(hexcol, part): groups.setdefault(hexcol, []).append(part)
    for i in range(len(atoms)):
        for j in range(i + 1, len(atoms)):
            A, B = np.array(atoms[i][1:]), np.array(atoms[j][1:])
            if np.linalg.norm(A - B) < 1.25 * (COV[atoms[i][0]] + COV[atoms[j][0]]):
                mid = (A + B) / 2
                put(EL[atoms[i][0]][0], cylinder(A, mid, 0.085, (0, 0, 0)))
                put(EL[atoms[j][0]][0], cylinder(mid, B, 0.085, (0, 0, 0)))
    for el, x, y, z in atoms:
        put(EL[el][0], uv_sphere((x, y, z), EL[el][1], (0, 0, 0)))
    return {h: merge(parts)[:2] + (None, merge(parts)[3]) for h, parts in groups.items()}


# ---------------------------------------------------------------- isosurfaces from the grids

def surface(vol, origin, step, level, color_fn=None, sample=None):
    """Marching cubes on a (smoothed) grid. Returns pos (Å), normals, colours, triangles."""
    v = zoom(vol.astype(np.float32), UPSAMPLE, order=3, mode="nearest") if UPSAMPLE > 1 else vol
    # scipy.zoom keeps the first and last sample in place, so the spacing differs slightly per axis
    sp = tuple(step * (n0 - 1) / (n1 - 1) for n0, n1 in zip(vol.shape, v.shape))
    verts, faces, normals, _ = marching_cubes(v, level=level, spacing=sp, gradient_direction="ascent")
    pos = verts + np.asarray(origin)
    return pos, normals, faces.astype(np.uint32), v, sp


def cloud(m, D):
    sh = m["shape"]
    rho = unpack(m["rho"], np.uint8).reshape(sh).astype(np.float32)
    esp = unpack(m["esp"], np.uint8).reshape(sh).astype(np.float32)
    level = (math.log10(ISO_RHO) - D["logMin"]) / (D["logMax"] - D["logMin"]) * 255
    step = m["step"]
    pos, nor, faces, _, _ = surface(rho, m["origin"], step, level)
    # potential at the vertices: trilinear sampling in the original grid
    gi = (pos - np.asarray(m["origin"])) / step
    e = map_coordinates(esp, gi.T, order=1, mode="nearest") / 127.5 - 1
    return pos, nor, ramp_uv(e), faces


def pair_surface(p):
    sh = p["shape"]
    v = unpack(p["data"], np.int8).reshape(sh).astype(np.float32)
    level = ISO_PAIR / p["scale"] * 127
    if v.max() <= level:
        return None
    pos, nor, faces, _, _ = surface(v, p["origin"], p["step"], level)
    return pos, nor, None, faces


# ---------------------------------------------------------------- orientation and glTF writer

def orientation(m):
    """Rotation rows as on the page: largest extent along x, flat side towards the viewer (z)."""
    return np.array(m["axes"]), np.array(m["center"])


def to_scene(parts, R, center):
    """parts: list of (pos, nor, uv, tri). Å -> metres, rotate to the page orientation, put the bottom on y = 0
    and centre x and z. Returns the parts in the same order."""
    out = [((pos - center) @ R.T * SCALE, nor @ R.T, uv, idx) for pos, nor, uv, idx in parts]
    allp = np.concatenate([p for p, *_ in out])
    shift = np.array([-(allp[:, 0].max() + allp[:, 0].min()) / 2, -allp[:, 1].min(), -(allp[:, 2].max() + allp[:, 2].min()) / 2])
    return [(p + shift, n, uv, i) for p, n, uv, i in out]


def write_glb(path, prims, texture=None):
    """prims: list of dicts {name, mesh=(pos, nor, uv|None, tri), rgb (linear), alpha, blend, tex}.
    Minimal binary glTF 2.0. If texture (PNG bytes) is given, prims with tex=True use it as base colour."""
    blob = bytearray(); views, accs, mats, meshdefs, nodes = [], [], [], [], []

    def add(data, target, comp=None, typ=None, count=None, mn=None, mx=None):
        while len(blob) % 4: blob.append(0)
        v = {"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)}
        if target: v["target"] = target
        views.append(v); blob.extend(data)
        if comp is None: return len(views) - 1
        a = {"bufferView": len(views) - 1, "componentType": comp, "count": count, "type": typ}
        if mn is not None: a["min"], a["max"] = mn, mx
        accs.append(a); return len(accs) - 1

    images = textures = samplers = None
    if texture is not None:
        iv = add(texture, None)
        images = [{"bufferView": iv, "mimeType": "image/png"}]
        samplers = [{"magFilter": 9729, "minFilter": 9729, "wrapS": 33071, "wrapT": 33071}]
        textures = [{"sampler": 0, "source": 0}]

    for pr in prims:
        pos, nor, uv, tri = pr["mesh"]
        pos = pos.astype(np.float32); nor = nor.astype(np.float32)
        attrs = {"POSITION": add(pos.tobytes(), 34962, 5126, "VEC3", len(pos), pos.min(0).tolist(), pos.max(0).tolist()),
                 "NORMAL": add(nor.tobytes(), 34962, 5126, "VEC3", len(nor))}
        if uv is not None:
            attrs["TEXCOORD_0"] = add(uv.astype(np.float32).tobytes(), 34962, 5126, "VEC2", len(uv))
        ai = add(tri.astype(np.uint32).ravel().tobytes(), 34963, 5125, "SCALAR", tri.size)
        pbr = {"baseColorFactor": [*pr["rgb"], pr["alpha"]], "metallicFactor": 0.0, "roughnessFactor": 0.45}
        if pr.get("tex"):
            pbr["baseColorFactor"] = [1, 1, 1, 1]
            pbr["baseColorTexture"] = {"index": 0}
        mat = {"pbrMetallicRoughness": pbr, "name": pr["name"]}
        if pr["blend"]: mat["alphaMode"] = "BLEND"; mat["doubleSided"] = True
        mats.append(mat)
        meshdefs.append({"name": pr["name"], "primitives": [{"attributes": attrs, "indices": ai, "material": len(mats) - 1}]})
        nodes.append({"mesh": len(meshdefs) - 1, "name": pr["name"]})
    gltf = {"asset": {"version": "2.0", "generator": "scripts/ar/export_ar.py"},
            "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}], "nodes": nodes, "meshes": meshdefs,
            "materials": mats, "accessors": accs, "bufferViews": views, "buffers": [{"byteLength": len(blob)}]}
    if images: gltf.update(images=images, textures=textures, samplers=samplers)
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * (-len(js) % 4)
    while len(blob) % 4: blob.append(0)
    gltf["buffers"][0]["byteLength"] = len(blob)
    js = json.dumps(gltf, separators=(",", ":")).encode(); js += b" " * (-len(js) % 4)
    total = 12 + 8 + len(js) + 8 + len(blob)
    with open(path, "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, total))
        f.write(struct.pack("<II", len(js), 0x4E4F534A)); f.write(js)
        f.write(struct.pack("<II", len(blob), 0x004E4942)); f.write(bytes(blob))
    return total


def atom_prims(groups, R, c):
    """One primitive per element colour, transformed together with the other parts of the model."""
    keys = list(groups)
    return keys, [groups[k] for k in keys]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(ROOT, "ar"))
    ap.add_argument("--only", default="", help="comma-separated keys, e.g. H2O,CH4")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    only = [k for k in a.only.split(",") if k]
    W, V = load_js("wolken-data.js", "WOLKEN"), load_js("vsepr-data.js", "VSEPR")
    png = ramp_png()
    for m in W["molecules"]:
        if only and m["key"] not in only: continue
        R, c = orientation(m)
        keys, atom_meshes = atom_prims(atoms_and_bonds(m["atoms"]), R, c)
        cl = cloud(m, W)
        scene = to_scene(atom_meshes + [cl], R, c)
        prims = [{"name": f"Atome {h}", "mesh": scene[i], "rgb": srgb_to_linear(hexrgb(h)), "alpha": 1.0, "blend": False} for i, h in enumerate(keys)]
        prims.append({"name": "Elektronenwolke", "mesh": scene[-1], "rgb": (1, 1, 1), "alpha": 1.0, "blend": True, "tex": True})
        size = write_glb(os.path.join(a.out, f"{m['key']}-wolke.glb"), prims, texture=png)
        print(f"{m['key']:4s} Wolke  {size / 1024:7.0f} kB  {len(cl[3])} Dreiecke")
    for m in V["molecules"]:
        if only and m["key"] not in only: continue
        wm = next(x for x in W["molecules"] if x["key"] == m["key"])
        R, c = orientation(wm)
        keys, atom_meshes = atom_prims(atoms_and_bonds(wm["atoms"]), R, c)
        lobes = {"bond": [], "lone": []}
        for p in m["pairs"]:
            sfc = pair_surface(p)
            if sfc is not None: lobes[p["kind"]].append(sfc)
        kinds = [k for k in ("bond", "lone") if lobes[k]]
        merged = [merge([(pp, nn, np.zeros((len(pp), 3)), ff) for pp, nn, _, ff in lobes[k]]) for k in kinds]
        merged = [(pp, nn, None, ff) for pp, nn, _, ff in merged]
        scene = to_scene(atom_meshes + merged, R, c)
        prims = [{"name": f"Atome {h}", "mesh": scene[i], "rgb": srgb_to_linear(hexrgb(h)), "alpha": 1.0, "blend": False} for i, h in enumerate(keys)]
        for j, k in enumerate(kinds):
            prims.append({"name": "Elektronenpaare " + ("Bindung" if k == "bond" else "frei"), "mesh": scene[len(keys) + j],
                          "rgb": srgb_to_linear(PAIRCOL[k]), "alpha": PAIR_ALPHA, "blend": True})
        size = write_glb(os.path.join(a.out, f"{m['key']}-paare.glb"), prims)
        print(f"{m['key']:4s} Paare   {size / 1024:7.0f} kB  {sum(len(v) for v in lobes.values())} Keulen")


if __name__ == "__main__":
    main()
