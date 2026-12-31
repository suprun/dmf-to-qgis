"""Selected DMF calculations, independent of the output provider."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import re
import struct
from typing import Optional


EPOCH = datetime(2006, 3, 24)
DATE_FORMATS = {
    "dd.mm.yyyy": "%d.%m.%Y",
    "hh:mm": "%H:%M",
    "dd.mm.yyyy hh:mm": "%d.%m.%Y %H:%M",
}
NUMBER_FORMAT = re.compile(r"(?:(/10000|/1000)\s+)?0(?:\.(0{1,10}))?( га)?")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class CalculationOptions:
    enabled: bool = True
    area_precision: Optional[int] = 3
    length_precision: Optional[int] = 3

    def __post_init__(self):
        for precision in (self.area_precision, self.length_precision):
            if precision is not None and precision not in range(7):
                raise ValueError("Точність має бути від 0 до 6 або повною.")


def formulas(parameters):
    """Only exact expressions with known masks are supported."""
    result = {}
    for index, parameter in parameters.items():
        if index <= 0 or not parameter.name.startswith("="):
            continue
        expression = parameter.name.split()[0].lower()
        mask = parameter.number_format.strip()
        if expression == "=timestamp" and mask.lower() in DATE_FORMATS:
            result[index] = ("date", DATE_FORMATS[mask.lower()])
        elif expression in ("=p[0]", "=p[-1]"):
            source = 0 if expression == "=p[0]" else -1
            base = parameters.get(source)
            base_mask = base.number_format if base else ""
            fmt = NUMBER_FORMAT.fullmatch(mask or "0.0000")
            if fmt and (not base_mask or NUMBER_FORMAT.fullmatch(base_mask)):
                scale = fmt[1] or base_mask.split(" ")[0]
                divisor = int(scale[1:]) if scale.startswith("/") else 1
                step = Decimal(1).scaleb(-len(fmt[2] or ""))
                result[index] = (source, (divisor, step, fmt[3] or ""))
    return result


def rounded(value, step):
    return value.quantize(step, rounding=ROUND_HALF_UP)


def coordinates(parts, precision):
    step = Decimal(1).scaleb(-precision) if precision is not None else None
    for part in parts:
        points = []
        for x, y, _ in part:
            x, y = Decimal(str(x)), Decimal(str(y))
            if step is not None:
                x, y = rounded(x, step), rounded(y, step)
            points.append((x, y))
        yield points


def ring_area(points):
    x0, y0 = points[0]
    return abs(sum((x - x0) * (v - y0) - (y - y0) * (u - x0)
                   for (x, y), (u, v) in zip(points, points[1:]))) / 2


def polygon_area(parts, precision, shape):
    if len(parts) == 1:
        return ring_area(next(coordinates(parts, precision)))
    # Use the same shell/hole assignment as the actual, unrounded geometry.
    if shape is None:
        if __package__:
            from .dmf_geometry import polygon_parts
        else:
            from dmf_geometry import polygon_parts
        polygons = polygon_parts(parts)
    elif shape.GetGeometryName() == "MULTIPOLYGON":
        polygons = [shape.GetGeometryRef(i) for i in range(shape.GetGeometryCount())]
    else:
        polygons = [shape]
    total = Decimal(0)
    for polygon in polygons:
        rings = (polygon.GetGeometryRef(i).GetPoints() for i in range(polygon.GetGeometryCount()))
        for i, ring in enumerate(coordinates(rings, precision)):
            area = ring_area(ring)
            total += area if i == 0 else -area
    return total


def lengths(parts, precision, show_segments):
    step = Decimal(1).scaleb(-precision) if precision is not None else None
    total = Decimal(0)
    segments = []
    for points in coordinates(parts, precision):
        for (x, y), (u, v) in zip(points, points[1:]):
            distance = ((x - u) ** 2 + (y - v) ** 2).sqrt()
            total += rounded(distance, step) if step is not None else distance
            if show_segments:
                # Display rounding is independent of the summation precision.
                segments.append(str(rounded(distance, CENT)).replace(".", ","))
    return rounded(total, CENT), "|".join(segments)


def calculate(record, label, parts, shape, options, active):
    result = {}
    if -9 in active:
        result["p_neg_9"] = "|".join(map(str, range(1, sum(map(len, parts)) + 1)))
    required = {source for source, _ in active.values()}
    metrics = {}
    if 0 in required and label.endswith("PolygonZ"):
        metrics[0] = polygon_area(parts, options.area_precision, shape)
        if 0 in active:
            result["dmf_area"] = float(metrics[0])
    if (-1 in required or -10 in active) and not label.endswith("PointZ"):
        metrics[-1], segments = lengths(parts, options.length_precision, -10 in active)
        if -1 in active:
            result["dmf_length"] = float(metrics[-1])
        if segments:
            result["p_neg_10"] = segments
    for index, (source, fmt) in active.items():
        if index <= 0:
            continue
        if source == "date":
            seconds = struct.unpack_from("<I", record.data, 30)[0]
            if seconds:
                result[f"p_{index}"] = (EPOCH + timedelta(seconds=seconds)).strftime(fmt)
        elif source in metrics:
            divisor, step, suffix = fmt
            value = rounded(metrics[source] / divisor, step)
            result[f"p_{index}"] = str(value).replace(".", ",") + suffix
    return result
