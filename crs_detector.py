"""Match DMF map labels and GIS-order metre coordinates to Ukrainian CRSs."""

from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Optional

from osgeo import osr

if Path(__file__).with_name("dmf_reader.py").exists():
    from .dmf_reader import FormatError
else:
    from research.prototype.dmf_reader import FormatError


REGIONS = {
    1: 9831, 5: 9832, 7: 9833, 12: 9834, 14: 9835, 18: 9836, 21: 9837,
    23: 9838, 26: 9839, 32: 9821, 35: 9840, 44: 9841, 46: 9851, 48: 9852,
    51: 9853, 53: 9854, 56: 9855, 59: 9856, 61: 9857, 63: 9858, 65: 9859,
    68: 9860, 71: 9861, 73: 9862, 74: 9863, 80: 9864, 85: 9865,
}
# Zone -> (full easting, easting without a zone prefix).
ZONES = {
    "USK2000": {i: (5558 + i, 5562 + i) for i in range(4, 8)},
    "SK42": {i: (28400 + i, 2490 + i) for i in range(4, 8)},
    "SK63": {i: (7824 + i, None) for i in range(1, 8)},
    "USK2000-3G": {i: (6374 + i, 6374 + i) for i in range(7, 14)},
}


@dataclass(frozen=True)
class Detection:
    status: str
    reason: str
    epsg: Optional[int] = None
    prefix: int = 0


def parse_label(label):
    text = label.upper().translate(str.maketrans("УСКМХГ", "USKMXG"))
    text = re.sub(r"[-‐‑–—_\s]+", "", text)
    text = text.replace("UCS2000", "USK2000").replace("CS63", "SK63")
    text = text.replace("LCS", "MSK").replace("ЗОНА", "").replace("ZONE", "")
    text = text.replace("USK20003G", "USK2000-3G")
    match = re.fullmatch(r"(MSK|USK2000-3G|USK2000|SK63|SK42)(.*)", text)
    if not match:
        return None
    family, suffix = match.groups()
    if not suffix:
        return family, None
    if family == "SK63" and suffix.startswith(("X", "(X")):
        suffix = suffix.replace("X", "", 1)
    match = re.fullmatch(r"(?:\((\d{1,2})\)[^\d]*|(\d{1,2})[^\d()]*)", suffix)
    if not match:
        return None
    return family, int(match[1] or match[2])


def in_area(epsg, bounds, prefix):
    """Check the EPSG area in its own datum, without a datum transformation."""
    src = osr.SpatialReference()
    if src.ImportFromEPSG(epsg) != 0:
        return None
    area = src.GetAreaOfUse()
    if not area:
        return None
    dst = src.CloneGeogCS()
    for ref in (src, dst):
        ref.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transform = osr.CoordinateTransformation(src, dst)
    for x in bounds[::2]:
        for y in bounds[1::2]:
            lon, lat, _ = transform.TransformPoint(x - prefix, y)
            if not (area.west_lon_degree <= lon <= area.east_lon_degree
                    and area.south_lat_degree <= lat <= area.north_lat_degree):
                return False
    return True


def detect(label, bounds):
    """Return a recommendation only when the complete map extent is consistent."""
    parsed = parse_label(label)
    if not parsed:
        return Detection("unknown", "Невідоме позначення СК." if label else
                         "У файлі DMF не вказано СК.")
    if not bounds or not all(map(math.isfinite, bounds)):
        return Detection("unknown", "Немає придатних координат для перевірки.")
    family, zone = parsed
    prefix = 0
    shortened = False
    if family == "MSK":
        epsg = REGIONS.get(zone)
        if not epsg:
            return Detection("unknown", "Невідомий код регіону МСК.")
    else:
        first, last = int(bounds[0] // 1000000), int(bounds[2] // 1000000)
        if first != last:
            return Detection("conflict", "Виявлено різні зональні префікси координат E.")
        if first and zone is not None and zone != first:
            return Detection("conflict", f"Зона {zone} у DMF суперечить префіксу E ({first}).")
        if zone is None:
            zone = first
        if zone not in ZONES[family]:
            return Detection("unknown", "Неможливо встановити зону за назвою та координатами.")
        full, short = ZONES[family][zone]
        epsg = full if first else short
        if not epsg:
            return Detection("unknown", "Для цієї СК потрібні повні зональні координати.")
        if family == "USK2000-3G":
            prefix = first * 1000000
        else:
            shortened = not first
    try:
        valid = in_area(epsg, bounds, prefix)
    except (RuntimeError, AttributeError, TypeError):
        valid = None
    if valid is None:
        return Detection("unknown", f"Не вдалося перевірити EPSG:{epsg} у локальній базі PROJ.")
    if not valid:
        return Detection("conflict", f"Межі карти виходять за область застосування EPSG:{epsg}.")
    if prefix:
        return Detection("probable", "Триградусна зона з префіксом у координаті E. "
                         "Перевірте суміщення з опорними точками.", epsg, prefix)
    if shortened:
        return Detection("probable", f"Скорочені координати E для зони {zone}.", epsg)
    return Detection("detected", "Позначення СК і межі карти узгоджуються.", epsg)


def scan(src, progress):
    """Stream records without retaining geometries or decoding object attributes."""
    if not parse_label(src.crs):
        return detect(src.crs, None)
    left = bottom = math.inf
    right = top = -math.inf
    for record in src:
        if (record.index - 1) % 100 == 0:
            progress(record.index - 1, src.count)
        try:
            record.check()
            parts = record.parts()
        except FormatError:
            # The importer skips these records and lists them in its report.
            continue
        for part in parts:
            for x, y, _ in part:
                if not math.isfinite(x) or not math.isfinite(y):
                    return Detection("conflict", "Некоректні координати в DMF.")
                left, right = min(left, x), max(right, x)
                bottom, top = min(bottom, y), max(top, y)
    progress(src.count, src.count)
    return detect(src.crs, (left, bottom, right, top))
