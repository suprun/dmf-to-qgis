"""Convert control vertices to 3D simple features without changing coordinates."""

from osgeo import ogr

TYPES = {
    "PointZ": ogr.wkbPoint25D,
    "MultiPointZ": ogr.wkbMultiPoint25D,
    "LineStringZ": ogr.wkbLineString25D,
    "MultiLineStringZ": ogr.wkbMultiLineString25D,
    "PolygonZ": ogr.wkbPolygon25D,
    "MultiPolygonZ": ogr.wkbMultiPolygon25D,
}


def build_line(part, ring=False):
    shape = ogr.Geometry(ogr.wkbLinearRing if ring else ogr.wkbLineString25D)
    for xyz in part:
        shape.AddPoint(*xyz)
    return shape


def combine(items, name):
    if len(items) == 1:
        return name, items[0]
    multi = "Multi" + name
    result = ogr.Geometry(TYPES[multi])
    for item in items:
        result.AddGeometry(item)
    return multi, result


def polygon_parts(parts):
    # Assign each ring to its smallest enclosing ring. Even depths are shells.
    rings = []
    for part in parts:
        poly = ogr.Geometry(ogr.wkbPolygon25D)
        poly.AddGeometry(build_line(part, ring=True))
        rings.append(poly)
    if len(rings) == 1:
        return rings
    sizes = [ring.Area() for ring in rings]
    order = sorted(range(len(rings)), key=sizes.__getitem__, reverse=True)
    depth = {}
    shells = {}
    for pos, i in enumerate(order):
        parent = next((j for j in reversed(order[:pos])
                       if sizes[j] > sizes[i] and rings[j].Contains(rings[i])), None)
        depth[i] = 0 if parent is None else depth[parent] + 1
        if depth[i] % 2:
            shells[parent].AddGeometry(rings[i].GetGeometryRef(0))
        else:
            shells[i] = rings[i].Clone()
    return list(shells.values())


def geometry(layer, parts):
    """Return OGR type label, geometry and optional diagnostic codes."""
    warnings = []
    if layer.kind not in (1, 3, 4):
        warnings.append("control_geometry")
    if layer.kind in (3, 4) or any(len(p) == 1 for p in parts):
        if layer.kind not in (3, 4):
            warnings.append("single_vertex")
        points = []
        for part in parts:
            for xyz in part:
                point = ogr.Geometry(ogr.wkbPoint25D)
                point.AddPoint(*xyz)
                points.append(point)
        return (*combine(points, "PointZ"), warnings)
    if layer.flags & 1:
        if all(len(p) >= 4 and p[0][:2] == p[-1][:2] for p in parts):
            return (*combine(polygon_parts(parts), "PolygonZ"), warnings)
        warnings.append("open_or_short_ring")
    lines = [build_line(part) for part in parts]
    return (*combine(lines, "LineStringZ"), warnings)
