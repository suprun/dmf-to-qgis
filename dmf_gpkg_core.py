"""Convert one or more DMF maps to independent 3D GeoPackages."""

import json
import os
from contextlib import suppress
from collections import Counter
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from osgeo import gdal, ogr, osr

if __package__:
    from .dmf_calculations import CalculationOptions
    from .dmf_geometry import TYPES, geometry
    from .dmf_reader import FormatError, Map
else:
    from dmf_calculations import CalculationOptions
    from dmf_geometry import TYPES, geometry
    from dmf_reader import FormatError, Map


VERSION = "0.1.0.2"
NUMERIC_FIELDS = ("dmf_z", "dmf_length", "dmf_area")
FIELDS = {
    "dmf_index": ogr.OFTInteger64, "dmf_layer": ogr.OFTString,
    "dmf_layer_id": ogr.OFTInteger64, "dmf_layer_idx": ogr.OFTInteger,
    "dmf_points": ogr.OFTInteger, "dmf_parts": ogr.OFTInteger,
    "dmf_flags": ogr.OFTInteger64, "dmf_attrs": ogr.OFTBinary,
    "dmf_offset": ogr.OFTInteger64, "dmf_kind": ogr.OFTInteger,
    "dmf_lengths": ogr.OFTString, "dmf_status": ogr.OFTString,
}


def parameter_type(name):
    return ogr.OFTReal if name in NUMERIC_FIELDS else ogr.OFTString


def spatial_reference(epsg):
    if epsg is None:
        return None
    srs = osr.SpatialReference()
    if epsg <= 0 or srs.ImportFromEPSG(epsg) != 0:
        raise ValueError(f"Невідомий EPSG {epsg}")
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def create_layer(db, layer, label, names, srs, ascii_tables, *, skip_service_attributes=False):
    base = re.sub(r"[^\w .(),’\-]", "_", layer.name.replace("'", "’")).strip() or "layer"
    if not base[0].isalnum() or base.lower().startswith(("gpkg_", "sqlite_", "rtree_")):
        base = "dmf_" + base
    if ascii_tables:
        base = f"dmf_{layer.index}".replace("-", "neg")
    name = f"{base}_{label}"
    number = 1
    while name.casefold() in names:
        name = f"{base}_{layer.index}_{number}_{label}"
        number += 1
    names.add(name.casefold())
    dest = db.CreateLayer(name, srs, TYPES[label], options=["GEOMETRY_NAME=geom"])
    if dest is None:
        raise RuntimeError(f"Не створено шар {name}")
    if skip_service_attributes:
        return dest
    for key, field_type in FIELDS.items():
        if dest.CreateField(ogr.FieldDefn(key, field_type)) != 0:
            raise RuntimeError(f"Не створено поле {key}")
    return dest


def attributes(record, layer, parts, warnings):
    return [record.index, layer.name, layer.code, layer.index, record.count,
            len(parts), record.flags, None, record.offset, layer.kind,
            ",".join(str(len(p)) for p in parts), ",".join(warnings)]


def decode(src, record, easting_prefix=0):
    record.check()
    layer = src.layers.get(record.layer_index)
    if layer is None:
        raise FormatError("Невідомий шар")
    raw = record.parts()
    parts = list(filter(bool, raw))
    if easting_prefix:
        parts = [[(x - easting_prefix, y, z) for x, y, z in part] for part in parts]
    label, shape, notes = geometry(layer, parts)
    if len(parts) != len(raw):
        notes.append("empty_part")
    if record.start + record.count * 34 < len(record.data):
        notes.append("extra_payload")
    return layer, parts, label, shape, notes


def insert(dest, record, layer, parts, shape, warnings, params, *, skip_service_attributes=False):
    feature = ogr.Feature(dest.GetLayerDefn())
    if not skip_service_attributes:
        for i, value in enumerate(attributes(record, layer, parts, warnings)):
            if value is not None:
                feature.SetField(i, value)
        if record.start > 54:
            feature.SetFieldBinaryFromHexString(7, record.data[54:record.start].hex())
    for name, value in params.items():
        feature.SetField(name, value)
    feature.SetGeometry(shape)
    if dest.CreateFeature(feature) != 0:
        raise RuntimeError(f"Помилка запису об’єкта {record.index}")


def write_map(src, db, epsg, ascii_tables=False, *, wkt=None, progress=None,
              easting_prefix=0, skip_service_attributes=False, extension=None):
    srs = spatial_reference(epsg)
    # QGIS WKT1 may lose axis details and cause GDAL to register a custom SRS.
    if wkt and epsg is None:
        srs = osr.SpatialReference()
        if srs.ImportFromWkt(wkt) != 0:
            raise ValueError("Не вдалося прочитати систему координат")
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tables, names, counts = {}, set(), Counter()
    field_aliases = {}
    warnings, issues = Counter(), []
    db.SetMetadataItem("DMF_CRS", src.crs or "unknown")
    db.SetMetadataItem("DMF_VERSION", src.version)
    if db.StartTransaction() != 0:
        raise RuntimeError("Не вдалося розпочати транзакцію")
    skipped = 0
    for record in src:
        if progress and (record.index - 1) % 100 == 0:
            progress(record.index - 1, src.count)
        try:
            layer, parts, label, shape, notes = decode(src, record, easting_prefix)
        except FormatError as exc:
            skipped += 1
            issues.append([record.index, record.offset, "skipped", str(exc)])
            continue
        key = layer.index, label
        if key not in tables:
            tables[key] = create_layer(
                db, layer, label, names, srs, ascii_tables,
                skip_service_attributes=skip_service_attributes)
        dest = tables[key]
        params = src.values(record, notes, label, parts, shape)
        if extension:
            params.update(extension.fields(src, record, parts, dest.GetName(), layer.index))
        fields = field_aliases.setdefault(dest.GetName(), {})
        for name in params:
            if name not in fields:
                kind = extension.field_type(name) if extension else parameter_type(name)
                if dest.CreateField(ogr.FieldDefn(name, kind)) != 0:
                    raise RuntimeError(f"Не створено поле {name}")
                fields[name] = src.aliases.get(name, name)
        insert(dest, record, layer, parts, shape, notes, params,
               skip_service_attributes=skip_service_attributes)
        counts[dest.GetName()] += 1
        if notes:
            warnings.update(notes)
            if notes != ["control_geometry"]:
                issues.append([record.index, record.offset, "warning", ",".join(notes)])
    if progress:
        progress(src.count, src.count)
    if extension:
        extension.write_tables(db, srs, progress, src.count)
    if db.CommitTransaction() != 0:
        raise RuntimeError("Помилка завершення транзакції")
    result = dict(version=VERSION, source=src.path.name, dmf=src.version,
                  compressed=src.compressed, crs=src.crs, epsg=epsg,
                  declared=src.count, written=sum(counts.values()), skipped=skipped,
                  tables=counts, warnings=warnings, issues=issues, aliases=field_aliases)
    if extension:
        extension.add_report(result)
    if progress:
        result["layers"] = {dest.GetName(): src.layers[i].name
                            for (i, label), dest in tables.items()}
        result["assigned_wkt"] = wkt
    return result


def ensure_new_target(target):
    target = Path(target)
    for path in (target, target.with_suffix(".json")):
        if os.path.lexists(path):
            raise FileExistsError(f"Файл уже існує: {path}. Виберіть іншу назву.")


def target_signature(path):
    """Identify the GeoPackage presented for confirmation, or a free path."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Перезапис можливий лише для звичайних файлів. {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_outputs(target, overwrite, write_report, confirmed):
    if any(Path(str(target) + ext).exists() for ext in ("-wal", "-shm", "-journal")):
        raise RuntimeError(f"GeoPackage використовується: {target}")
    if write_report:
        if not overwrite:
            ensure_new_target(target)
    elif target_signature(target) != confirmed:
        raise FileExistsError("Файл GeoPackage змінився після вибору. Повторіть імпорт.")


def publish_new(source, output):
    # Windows rename refuses existing entries; POSIX rename replaces them.
    if os.name == "nt":
        os.rename(source, output)
    else:
        os.link(source, output)


def publish_result(path, log, target, report, overwrite):
    if overwrite:
        os.replace(path, target)
        os.replace(log, report)
        return
    created = []
    try:
        for source, output in ((path, target), (log, report)):
            original = source.stat()
            publish_new(source, output)
            created.append((output, original))
    except OSError as exc:
        for published, original in reversed(created):
            with suppress(OSError):
                if os.path.samestat(published.stat(), original):
                    published.unlink()
        if isinstance(exc, FileExistsError):
            raise FileExistsError(
                f"Файл уже існує: {output}. Виберіть іншу назву.") from exc
        raise


def publish_plugin(path, target, confirmed):
    check_outputs(target, False, False, confirmed)
    if confirmed is not None:
        os.replace(path, target)
    else:
        publish_new(path, target)


def convert(source, target, epsg=None, overwrite=False, ascii_tables=False, *,
            wkt=None, progress=None, crs_report=None, skip_service_attributes=False,
            force_z=False, write_report=True, confirmed=None, calculations=CalculationOptions(),
            extension=None):
    """Return the report in memory. The CLI also writes it next to the GeoPackage."""
    source, target = Path(source), Path(target)
    if target.suffix.lower() != ".gpkg" or source.resolve() == target.resolve():
        raise ValueError("Потрібен окремий вихідний файл .gpkg")
    check_outputs(target, overwrite, write_report, confirmed)
    target.parent.mkdir(parents=True, exist_ok=True)
    reader = Map(source, force_z=force_z, calculations=calculations, drawing=extension)
    with TemporaryDirectory(dir=target.parent) as tmp, reader as src:
        path = Path(tmp) / "map.gpkg"
        db = ogr.GetDriverByName("GPKG").CreateDataSource(
            str(path), options=["VERSION=1.3"])
        if db is None:
            raise RuntimeError(f"Не вдалося створити {target}")
        try:
            prefix = crs_report["applied_prefix"] if crs_report else 0
            result = write_map(src, db, epsg, ascii_tables, wkt=wkt, progress=progress,
                               easting_prefix=prefix,
                               skip_service_attributes=skip_service_attributes,
                               extension=extension)
            if crs_report:
                result["crs_detection"] = crs_report
        except Exception:
            # Deferred GPKG triggers may refer to rolled-back temporary tables.
            gdal.PushErrorHandler("CPLQuietErrorHandler")
            try:
                with suppress(RuntimeError):
                    db.RollbackTransaction()
                with suppress(RuntimeError):
                    if hasattr(db, "Close"):
                        db.Close()
            finally:
                gdal.PopErrorHandler()
            db = None
            raise
        finally:
            if hasattr(db, "Close"):
                db.Close()
            db = None
        if progress:
            progress(result["declared"], result["declared"])
            if not result["written"]:
                raise FormatError("Карта не містить придатної для імпорту геометрії")
        if extension:
            extension.finalize(path, epsg, wkt, progress, result["declared"])
        if write_report:
            log = path.with_suffix(".json")
            log.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
            check_outputs(target, overwrite, write_report, confirmed)
            publish_result(path, log, target, target.with_suffix(".json"), overwrite)
        else:
            publish_plugin(path, target, confirmed)
    return result
