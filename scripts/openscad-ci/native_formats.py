"""Verify relocated native CLI format output with independent readers."""

import hashlib
import json
import math
import struct
import subprocess
import xml.etree.ElementTree as ET
import zipfile
import zlib

MODEL_NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
CT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
MODEL_REL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
MODEL_TYPE = "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"


def cube_geometry(vertices, triangles):
    if len(triangles) != 12 or any(not math.isfinite(c) for v in vertices for c in v):
        raise ValueError("Expected 12 triangles with finite coordinates")
    if any(len(set(face)) != 3 or any(i < 0 or i >= len(vertices) for i in face)
           for face in triangles):
        raise ValueError("Invalid cube triangle indices")
    bounds = [[min(axis), max(axis)] for axis in zip(*vertices)]
    if bounds != [[0, 7], [0, 11], [0, 13]]:
        raise ValueError(f"Unexpected cube bounds: {bounds}")
    return {"triangles": len(triangles), "bounds": bounds}


def read_stl(path):
    data = path.read_bytes()
    count, = struct.unpack_from("<I", data, 80)
    if len(data) != 84 + count * 50:
        raise ValueError("Invalid binary STL length")
    vertices = []
    for record in struct.iter_unpack("<12fH", data[84:]):
        vertices.extend((record[3:6], record[6:9], record[9:12]))
    return cube_geometry(vertices, [(i, i + 1, i + 2) for i in range(0, len(vertices), 3)])


def read_3mf(path):
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError("Bad 3MF ZIP member CRC")
        relationships = ET.fromstring(archive.read("_rels/.rels"))
        targets = [part.attrib["Target"] for part in relationships.findall(REL_NS + "Relationship")
                   if part.get("Type") == MODEL_REL and part.get("TargetMode", "Internal") == "Internal"]
        if len(targets) != 1:
            raise ValueError("Expected one internal 3MF model relationship")
        target = targets[0].lstrip("/")
        types = ET.fromstring(archive.read("[Content_Types].xml"))
        overrides = {p.get("PartName"): p.get("ContentType") for p in types.findall(CT_NS + "Override")}
        defaults = {p.get("Extension"): p.get("ContentType") for p in types.findall(CT_NS + "Default")}
        if overrides.get("/" + target, defaults.get(target.rsplit(".", 1)[-1])) != MODEL_TYPE:
            raise ValueError("Invalid 3MF model content type")
        model = ET.fromstring(archive.read(target))
    if model.tag != MODEL_NS + "model" or model.get("unit", "millimeter") != "millimeter":
        raise ValueError("Expected a 3MF model measured in millimeters")
    items = model.findall(f"{MODEL_NS}build/{MODEL_NS}item")
    objects = model.findall(f"{MODEL_NS}resources/{MODEL_NS}object")
    if len(items) != 1:
        raise ValueError("Expected a single untransformed 3MF build item")
    transform = items[0].get("transform")
    if transform is not None and tuple(map(float, transform.split())) != (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0):
        raise ValueError("Expected an identity 3MF build transform")
    meshes = [obj.find(MODEL_NS + "mesh") for obj in objects if obj.get("id") == items[0].get("objectid")]
    if len(meshes) != 1 or meshes[0] is None:
        raise ValueError("Expected a mesh referenced by the 3MF build item")
    vertices = [tuple(float(v.attrib[a]) for a in ("x", "y", "z"))
                for v in meshes[0].findall(f"{MODEL_NS}vertices/{MODEL_NS}vertex")]
    triangles = [tuple(int(t.attrib[a]) for a in ("v1", "v2", "v3"))
                 for t in meshes[0].findall(f"{MODEL_NS}triangles/{MODEL_NS}triangle")]
    return {"unit": "millimeter", **cube_geometry(vertices, triangles)}


def read_png(path):
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature")
    pixels = bytearray()
    width = height = stride = 0
    offset = 8
    while offset < len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        payload = data[offset + 8:offset + 8 + size]
        crc, = struct.unpack_from(">I", data, offset + 8 + size)
        if crc != zlib.crc32(kind + payload):
            raise ValueError("Invalid PNG chunk CRC")
        if kind == b"IHDR" and offset == 8:
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
            if (width, height) != (256, 256) or depth != 8 or color not in (2, 6) or any((compression, filtering, interlace)):
                raise ValueError("Expected a 256×256 RGB or RGBA PNG")
            stride = width * (3 if color == 2 else 4) + 1
        elif kind == b"IDAT":
            pixels.extend(payload)
        elif kind == b"IEND" and stride and not payload and offset + 12 == len(data):
            rows = zlib.decompress(pixels)
            if len(rows) == height * stride and all(value <= 4 for value in rows[::stride]):
                return {"width": width, "height": height}
            raise ValueError("Invalid decoded PNG scanlines")
        offset += size + 12
    raise ValueError("Missing PNG end chunk")


def verify_native_formats(binary, directory, env, support_3mf, identity):
    directory.mkdir()
    model = directory / "cube.scad"
    model.write_text("cube([7,11,13]);\n", encoding="utf-8")
    checks = [("stl", ["--export-format=binstl"], read_stl),
              ("png", ["--preview", "--imgsize=256,256"], read_png)]
    if support_3mf:
        checks.append(("3mf", [], read_3mf))
    report = {"schemaVersion": 1, **identity, "results": []}
    try:
        for extension, flags, validate in checks:
            artifact = directory / f"cube.{extension}"
            argv = [str(binary), *flags, "-o", str(artifact), str(model)]
            result = subprocess.run(argv, cwd=directory, env=env, text=True, errors="replace",
                                    capture_output=True, timeout=120)
            entry = {"format": extension, "argv": argv, "exitCode": result.returncode,
                     "stdout": result.stdout, "stderr": result.stderr, "status": "FAIL"}
            report["results"].append(entry)
            if result.returncode:
                raise RuntimeError(f"OpenSCAD failed to export {extension}")
            entry["sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
            entry["geometry"] = validate(artifact)
            entry["status"] = "PASS"
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        (directory / "native-format-report.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8")
