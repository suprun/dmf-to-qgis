"""Background DMF conversion and main-thread registration of QGIS layers."""

from collections import Counter, defaultdict, deque
from functools import cmp_to_key
from pathlib import Path
from time import monotonic, perf_counter

from osgeo import ogr
from qgis.core import (
    Qgis, QgsCoordinateReferenceSystem, QgsFeature, QgsField, QgsFields, QgsGeometry,
    QgsMemoryProviderUtils, QgsProject, QgsRectangle, QgsTask,
    QgsVectorLayer, QgsWkbTypes,
)
from qgis.PyQt.QtCore import (
    QByteArray, QCollator, QLocale, QMetaType, Qt, QTimer, QVariant, QT_VERSION,
)

from .crs_detector import Detection, scan

if Path(__file__).with_name("dmf_gpkg_core.py").exists():
    from .dmf_calculations import CalculationOptions
    from .dmf_gpkg_core import (
        FIELDS, NUMERIC_FIELDS, attributes, convert, decode, parameter_type, target_signature,
    )
    from .dmf_reader import FormatError, Map
else:
    # Running directly from a source checkout before packaging.
    from research.prototype.dmf_calculations import CalculationOptions
    from research.prototype.dmf_gpkg_core import (
        FIELDS, NUMERIC_FIELDS, attributes, convert, decode, parameter_type, target_signature,
    )
    from research.prototype.dmf_reader import FormatError, Map


GUI_BUDGET = 0.025
BATCH_RECORDS = 128
BATCH_VERTICES = 5000

# QGIS 3.38 introduced the QMetaType overload even in Qt 5 builds.
USE_META_TYPE = Qgis.QGIS_VERSION_INT >= 33800 or QT_VERSION >= 0x060000
FIELD_TYPE = QMetaType.Type if USE_META_TYPE else QVariant
MEMORY_TYPES = {
    ogr.OFTString: FIELD_TYPE.QString if USE_META_TYPE else FIELD_TYPE.String,
    ogr.OFTInteger: FIELD_TYPE.Int,
    ogr.OFTInteger64: FIELD_TYPE.LongLong,
    ogr.OFTBinary: FIELD_TYPE.QByteArray if USE_META_TYPE else FIELD_TYPE.ByteArray,
    ogr.OFTReal: FIELD_TYPE.Double,
}


def preview(path):
    with Map(path) as src:
        return src.version, src.count, src.crs


class DetectionTask(QgsTask):
    def __init__(self, source, callback):
        super().__init__(f"Перевірка СК — {source.name}", QgsTask.Flag.CanCancel)
        self.source = source
        self.callback = callback
        self.result = Detection("unknown", "Перевірку СК скасовано.")

    def update_progress(self, done, total):
        if self.isCanceled():
            raise InterruptedError
        self.setProgress(100.0 * done / max(total, 1))

    def run(self):
        try:
            with Map(self.source) as src:
                self.result = scan(src, self.update_progress)
            return True
        except InterruptedError:
            return False
        except Exception as exc:
            self.result = Detection("unknown", f"Не вдалося перевірити координати. {exc}")
            return False

    def finished(self, success):
        callback, self.callback = self.callback, None
        if callback:
            if self.isCanceled():
                self.result = Detection("unknown", "Перевірку СК скасовано.")
            callback(self)


class ImportTask(QgsTask):
    def __init__(self, source, target, wkt, callback, crs_report, *,
                 skip_service_attributes=False, force_z=False, confirmed=None,
                 calculations=CalculationOptions()):
        super().__init__(f"Імпорт DMF — {source.name}", QgsTask.Flag.CanCancel)
        self.source = source
        self.target = target
        self.wkt = wkt
        self.crs_report = crs_report
        self.confirmed = confirmed
        self.published = False
        self.calculations = calculations
        self.skip_service_attributes = skip_service_attributes
        self.force_z = force_z
        self.callback = callback
        self.report = None
        self.error = ""
        self.progress_slot = None
        self.timings = {}

    def update_progress(self, done, total):
        if self.isCanceled():
            raise InterruptedError("Імпорт скасовано")
        self.setProgress(98.0 * done / max(total, 1))

    def run(self):
        started = perf_counter()
        try:
            self.update_progress(0, 1)
            self.report = convert(
                self.source, self.target, ascii_tables=True, write_report=False,
                confirmed=self.confirmed,
                epsg=self.crs_report["selected_epsg"], wkt=self.wkt,
                progress=self.update_progress, crs_report=self.crs_report,
                skip_service_attributes=self.skip_service_attributes, force_z=self.force_z,
                calculations=self.calculations)
            self.published = True
            self.setProgress(100)
            return True
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            return False
        finally:
            self.timings["read"] = perf_counter() - started

    def disconnect_progress(self):
        if self.progress_slot is not None:
            self.progressChanged.disconnect(self.progress_slot)
            self.progress_slot = None

    def finished(self, success):
        self.disconnect_progress()
        callback, self.callback = self.callback, None
        if callback:
            callback(self, success)


def memory_fields():
    fields = QgsFields()
    for name, kind in FIELDS.items():
        fields.append(QgsField(name, MEMORY_TYPES[kind]))
    return fields


def configure_fields(layer, aliases):
    """Show the recorded parameters before provider IDs and diagnostic fields."""
    fields = layer.fields()
    for i, name in enumerate(fields.names()):
        if name in aliases:
            layer.setFieldAlias(i, aliases[name])

    def order(column):
        name = column.name
        if name.startswith("p_"):
            return 0, int(name[2:].replace("neg_", "-"))
        return (1 if name in NUMERIC_FIELDS or name == "dmf_table" else 2), 0

    config = layer.attributeTableConfig()
    config.update(fields)
    config.setColumns(sorted(config.columns(), key=order))
    layer.setAttributeTableConfig(config)


class MemoryImport:
    """Build providers on the GUI thread in short batches, without a disk store."""

    target = None

    def __init__(self, source, wkt, callback, progress, crs_report, *,
                 skip_service_attributes=False, force_z=False, calculations=CalculationOptions()):
        self.source = source
        self.prefix = crs_report["applied_prefix"]
        self.callback = callback
        self.progress = progress
        code = crs_report["selected_epsg"]
        self.crs = (QgsCoordinateReferenceSystem(f"EPSG:{code}") if code
                    else QgsCoordinateReferenceSystem())
        if wkt and not self.crs.isValid():
            self.crs.createFromWkt(wkt)
        self.fields = QgsFields() if skip_service_attributes else memory_fields()
        self.calculations = calculations
        self.force_z = force_z
        self.layers = {}
        self.columns = defaultdict(dict)
        self.timer = QTimer()
        self.timer.timeout.connect(self.step)
        self.reader = None
        self.pending = deque()
        self.exhausted = False
        self.done = False
        self.stepping = False
        self.started = perf_counter()
        self.max_step = 0.0
        self.timings = {}
        self.error = ""
        self.report = dict(skipped=0, written=0, warnings=Counter(), issues=[])

    def start(self):
        self.timer.start(1)

    def cancel(self):
        if not self.done:
            self.error = "Імпорт скасовано"
            self.finish(False)

    def finish(self, success):
        if self.done:
            return
        self.done = True
        self.timer.stop()
        self.timer.timeout.disconnect(self.step)
        if self.reader:
            self.reader.__exit__(None, None, None)
            self.reader = self.records = None
        self.timings["read"] = perf_counter() - self.started
        callback, self.callback = self.callback, None
        try:
            if callback:
                callback(self, success)
        finally:
            self.layers.clear()
            self.pending.clear()
            self.progress = None

    def feature(self, record):
        layer, parts, label, shape, notes = decode(self.reader, record, self.prefix)
        key = layer.index, label
        if key not in self.layers:
            dest = QgsMemoryProviderUtils.createMemoryLayer(
                layer.name or str(layer.index), self.fields, QgsWkbTypes.parseType(label),
                self.crs)
            if not dest or not dest.isValid() or dest.fields().count() != self.fields.count():
                raise RuntimeError(f"Не вдалося створити тимчасовий шар «{layer.name}»")
            if not self.crs.isValid():
                dest.setCrs(self.crs, False)
            self.layers[key] = dest
        geom = QgsGeometry()
        geom.fromWkb(bytes(shape.ExportToWkb()))
        if geom.isNull() or not QgsWkbTypes.hasZ(geom.wkbType()):
            raise FormatError("Не вдалося прочитати геометрію XYZ")
        params = self.reader.values(record, notes, label, parts, shape)
        values = []
        if self.fields.count():
            values = attributes(record, layer, parts, notes)
            if record.start > 54:
                values[7] = QByteArray(bytes(record.data[54:record.start]))
        self.report["warnings"].update(notes)
        if any(note.startswith("attribute_") for note in notes):
            self.report["issues"].append((record.index, record.offset, ",".join(notes)))
        return key, (geom, values, params)

    def append_batch(self, key, rows):
        dest = self.layers[key]
        columns = self.columns[key]
        added = []
        for _, _, params in rows:
            for name in params:
                if name not in columns:
                    columns[name] = self.reader.aliases.get(name, name)
                    kind = parameter_type(name)
                    added.append(QgsField(name, MEMORY_TYPES[kind]))
        provider = dest.dataProvider()
        if added:
            if not provider.addAttributes(added):
                raise RuntimeError(f"Не вдалося додати поля шару «{dest.name()}»")
            dest.updateFields()
        # Finalize the batch after discovering fields, including those in its last row.
        fields = dest.fields()
        items = []
        for geom, values, params in rows:
            item = QgsFeature(fields)
            item.setGeometry(geom)
            item.setAttributes(values + [params.get(name) for name in columns])
            items.append(item)
        ok, inserted = provider.addFeatures(items)
        if not ok or len(inserted) != len(items):
            raise RuntimeError("Помилка додавання тимчасових об’єктів")
        self.report["written"] += len(items)

    def step(self):
        if self.done or self.stepping:
            return
        self.stepping = True
        started = perf_counter()
        try:
            deadline = monotonic() + GUI_BUDGET
            if not self.reader:
                self.reader = Map(self.source, force_z=self.force_z,
                                  calculations=self.calculations).__enter__()
                self.records = iter(self.reader)
            drained = False
            while self.pending:
                drained = True
                key, rows = self.pending.popleft()
                self.append_batch(key, rows)
                if monotonic() >= deadline:
                    break
            if (not self.pending and not self.exhausted
                    and (not drained or monotonic() < deadline)):
                batch = defaultdict(list)
                vertices = 0
                for _ in range(BATCH_RECORDS):
                    try:
                        record = next(self.records)
                    except StopIteration:
                        self.exhausted = True
                        break
                    try:
                        key, item = self.feature(record)
                        batch[key].append(item)
                        vertices += record.count
                    except FormatError as exc:
                        self.report["skipped"] += 1
                        self.report["issues"].append((record.index, str(exc)))
                    if vertices >= BATCH_VERTICES or monotonic() >= deadline:
                        break
                self.pending.extend(batch.items())
                while self.pending and monotonic() < deadline:
                    key, rows = self.pending.popleft()
                    self.append_batch(key, rows)
            done = self.report["skipped"] + self.report["written"]
            if self.progress:
                self.progress(int(100 * done / max(1, self.reader.count)))
            if self.done or self.pending or not self.exhausted:
                return
            if not self.report["written"]:
                raise FormatError("Карта не містить придатної для імпорту геометрії")
            self.max_step = max(self.max_step, perf_counter() - started)
            self.finish(True)
        except Exception as exc:
            if not self.done:
                self.error = str(exc) or type(exc).__name__
                self.finish(False)
        finally:
            self.max_step = max(self.max_step, perf_counter() - started)
            self.stepping = False


def disk_layers(task):
    names = task.report["layers"]
    frequencies = Counter(names.values())
    options = QgsVectorLayer.LayerOptions()
    options.skipCrsValidation = True
    for table, expected in task.report["tables"].items():
        name = names[table] or table
        if frequencies[name] > 1:
            name = f"{name} ({table.rsplit('_', 1)[-1]})"
        uri = f"{task.target.resolve().as_posix()}|layername={table}"
        layer = QgsVectorLayer(uri, name, "ogr", options)
        if not layer.isValid() or layer.featureCount() != expected:
            raise RuntimeError(f"Не вдалося прочитати шар «{name}»")
        configure_fields(layer, task.report["aliases"][table])
        yield layer


def sort_layers_by_geometry(layers):
    order = {QgsWkbTypes.GeometryType.PointGeometry: 0,
             QgsWkbTypes.GeometryType.LineGeometry: 1,
             QgsWkbTypes.GeometryType.PolygonGeometry: 2}
    collator = QCollator(QLocale("uk_UA"))
    collator.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    # Qt 6 on Windows can retain case differences in QCollator.sortKey().
    name_key = cmp_to_key(collator.compare)
    layers.sort(key=lambda layer: (
        order.get(layer.geometryType(), 3), name_key(layer.name())))


class LayerFinalizer:
    """Prepare and register one layer per event-loop turn, with rollback."""

    def __init__(self, job, callback, progress, canvas, zoom, sort_layers):
        self.source = job.source
        self.target = job.target
        self.report = job.report
        self.callback = callback
        self.progress = progress
        self.canvas = canvas
        self.zoom = zoom
        self.sort_layers = sort_layers
        self.zoom_error = ""
        self.error = ""
        self.timings = dict(job.timings)
        self.max_step = getattr(job, "max_step", 0.0)
        self.project = QgsProject.instance()
        self.layers = []
        # MemoryImport releases its containers immediately after this hand-off.
        self.entries = list(job.layers.items()) if not self.target else []
        self.aliases = dict(job.columns) if not self.target else {}
        self.names = Counter(layer.name() for _, layer in self.entries)
        self.providers = iter(disk_layers(job)) if self.target else None
        self.total = len(self.report["tables"]) if self.target else len(self.entries)
        self.published = bool(self.target)
        self.index = 0
        self.phase = "prepare"
        self.phase_started = perf_counter()
        self.group = None
        self.registered = []
        self.render_paused = False
        self.was_frozen = False
        self.bounds = QgsRectangle()
        self.settings = None
        self.done = False
        self.stepping = False
        self.timer = QTimer()
        self.timer.timeout.connect(self.step)

    def start(self):
        self.progress(self, 85, "Підготовка шарів")
        if not self.done:
            self.timer.start(1)

    def cancel(self):
        if not self.done:
            self.error = "Імпорт скасовано"
            self.finish(False)

    def change_phase(self, phase):
        self.timings[self.phase] = perf_counter() - self.phase_started
        self.phase = phase
        self.index = 0
        self.phase_started = perf_counter()

    def step(self):
        if self.done or self.stepping:
            return
        self.stepping = True
        started = perf_counter()
        try:
            if not self.total:
                raise FormatError("Карта не містить придатної для імпорту геометрії")
            if self.phase == "prepare":
                if self.target:
                    layer = next(self.providers)
                else:
                    key, layer = self.entries[self.index]
                    configure_fields(layer, self.aliases[key])
                    if self.names[layer.name()] > 1:
                        layer.setName(f"{layer.name()} ({key[1]})")
                    layer.updateExtents()
                if self.done:
                    return
                self.layers.append(layer)
                self.index += 1
                self.progress(self, 85 + 10 * self.index / self.total,
                              "Підготовка шарів")
                if not self.done and self.index == self.total:
                    if self.sort_layers:
                        sort_layers_by_geometry(self.layers)
                    self.change_phase("register")
            elif self.phase == "register":
                if self.group is None:
                    self.was_frozen = self.canvas.isFrozen()
                    self.canvas.freeze(True)
                    self.render_paused = True
                    self.group = self.project.layerTreeRoot().insertGroup(0, self.source.stem)
                layer = self.layers[self.index]
                self.registered.append(layer.id())
                registered = self.project.addMapLayer(layer, False)
                if self.done:
                    return
                if registered is None:
                    raise RuntimeError("Не всі шари зареєстровано у проєкті")
                self.group.addLayer(layer)
                if self.done:
                    return
                self.index += 1
                self.progress(self, 95 + 4 * self.index / self.total, "Додавання шарів")
                if not self.done and self.index == self.total:
                    self.change_phase("extent" if self.zoom else "finish")
                    if self.zoom:
                        self.settings = self.canvas.mapSettings()
            elif self.phase == "extent":
                if self.zoom and not self.zoom_error:
                    try:
                        layer = self.layers[self.index]
                        if layer.crs().isValid():
                            self.bounds.combineExtentWith(
                                self.settings.layerExtentToOutputExtent(layer, layer.extent()))
                    except Exception as exc:
                        self.zoom_error = str(exc)
                self.index += 1
                self.progress(self, 99, "Завершення імпорту")
                if not self.done and self.index == self.total:
                    self.change_phase("finish")
            else:
                if self.zoom and not self.zoom_error:
                    try:
                        if self.bounds.isEmpty():
                            self.canvas.setCenter(self.bounds.center())
                        else:
                            self.bounds.scale(1.05)
                            self.canvas.setExtent(self.bounds)
                    except Exception as exc:
                        self.zoom_error = str(exc)
                self.max_step = max(self.max_step, perf_counter() - started)
                self.finish(True)
        except Exception as exc:
            if not self.done:
                self.error = str(exc) or type(exc).__name__
                self.finish(False)
        finally:
            self.max_step = max(self.max_step, perf_counter() - started)
            self.stepping = False

    def finish(self, success):
        if self.done:
            return
        self.done = True
        self.timer.stop()
        self.timer.timeout.disconnect(self.step)
        self.timings[self.phase] = perf_counter() - self.phase_started
        try:
            if not success:
                ids = [key for key in self.registered if self.project.mapLayer(key)]
                self.project.removeMapLayers(ids)
                if self.group is not None:
                    try:
                        parent = self.group.parent()
                        if parent and not self.group.children():
                            parent.removeChildNode(self.group)
                    except RuntimeError:
                        pass
        finally:
            if self.render_paused:
                self.canvas.freeze(self.was_frozen)
                if not self.was_frozen:
                    self.canvas.refresh()
                self.render_paused = False
        callback, self.callback = self.callback, None
        try:
            if success and self.progress:
                self.progress(self, 100, "Завершено")
            if callback:
                callback(self, success)
        finally:
            if self.providers is not None:
                self.providers.close()
            self.entries.clear()
            self.aliases.clear()
            self.layers.clear()
            self.registered.clear()
            self.group = self.canvas = self.settings = self.progress = None
