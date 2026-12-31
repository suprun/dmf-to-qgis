"""QGIS menu, toolbar and lifecycle for importing DMF maps."""

from functools import partial
from pathlib import Path

from qgis.core import QgsApplication, QgsMessageLog, QgsProject
from qgis.gui import QgsCustomDropHandler
from qgis.PyQt.QtCore import QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QDesktopServices, QIcon
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .dialog import ImportDialog
from .importer import ImportTask, LayerFinalizer, MemoryImport


TITLE = "DMF to QGIS"
HELP_URL = "https://github.com/suprun/dmf-to-qgis/blob/main/README.md"


class DmfDropHandler(QgsCustomDropHandler):
    dropped = pyqtSignal(str, int)

    def __init__(self):
        super().__init__()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.deliver)
        self.first = None
        self.skipped = 0

    def handleFileDrop(self, file):
        if not file or Path(file).suffix.lower() != ".dmf":
            return False
        # QGIS calls this once per file in the same drop event.
        if self.first is None:
            self.first = file
            self.timer.start(0)
        else:
            self.skipped += 1
        return True

    def deliver(self):
        first, skipped = self.first, self.skipped
        self.first = None
        self.skipped = 0
        self.dropped.emit(first, skipped)


class DmfPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.help_action = None
        self.drop_handler = None
        self.dialog = None
        self.job = None

    def initGui(self):
        if self.action is not None:
            return
        icon = QIcon(str(Path(__file__).with_name("icon.svg")))
        self.action = QAction(icon, "Імпортувати DMF…", self.iface.mainWindow())
        self.action.setObjectName("dmf2qgis_import")
        self.action.setToolTip("Імпортувати карту DMF (.dmf)")
        self.action.triggered.connect(self.open_dialog)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToVectorMenu(TITLE, self.action)
        help_icon = QgsApplication.getThemeIcon("/mActionHelpContents.svg")
        self.help_action = QAction(help_icon, "Довідка", self.iface.mainWindow())
        self.help_action.setObjectName("dmf2qgis_help")
        self.help_action.triggered.connect(self.open_help)
        self.iface.addPluginToVectorMenu(TITLE, self.help_action)
        self.drop_handler = DmfDropHandler()
        self.drop_handler.dropped.connect(self.open_dropped)
        self.iface.registerCustomDropHandler(self.drop_handler)
        QgsProject.instance().cleared.connect(self.stop)

    def open_help(self):
        if not QDesktopServices.openUrl(QUrl(HELP_URL)):
            self.iface.messageBar().pushWarning(
                TITLE, f"Не вдалося відкрити довідку. Відкрийте в браузері {HELP_URL}")

    def open_dropped(self, path, skipped):
        if self.job is not None:
            self.iface.messageBar().pushWarning(
                TITLE, "Імпорт уже триває. Перетягніть файл після його завершення.")
            return
        self.open_dialog()
        self.dialog.select_source(path)
        if skipped:
            self.iface.messageBar().pushWarning(
                TITLE, f"Вибрано перший файл DMF. Пропущено файлів DMF — {skipped}.")

    def open_dialog(self):
        if self.dialog is None:
            self.dialog = ImportDialog(self.iface.mainWindow(), self.action.icon())
            self.dialog.help_button.clicked.connect(self.help_action.trigger)
            self.dialog.start.connect(self.start)
            self.dialog.cancel.connect(self.cancel)
        if not self.dialog.isVisible() and not self.dialog.running:
            self.dialog.set_status()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def start(self):
        if self.job is not None:
            return
        dialog = self.dialog
        try:
            params = dialog.parameters()
            if not params:
                return
            source, target, wkt, crs_report, confirmed = params
            skip_service_attributes = not dialog.service_attributes.isChecked()
            force_z = dialog.force_z.isChecked()
            calculations = dialog.calculation_options()
            dialog.busy(True)
            dialog.set_status("Читання карти…")
            if target is None:
                self.job = MemoryImport(
                    source, wkt, self.finished, None, crs_report,
                    skip_service_attributes=skip_service_attributes, force_z=force_z,
                    calculations=calculations)
                self.job.progress = partial(self.progress, self.job)
                self.progress(self.job, 0)
                self.job.start()
            else:
                self.job = ImportTask(
                    source, target, wkt, self.finished, crs_report,
                    skip_service_attributes=skip_service_attributes, force_z=force_z,
                    confirmed=confirmed, calculations=calculations)
                self.job.progress_slot = partial(self.progress, self.job)
                self.job.progressChanged.connect(self.job.progress_slot)
                self.progress(self.job, 0)
                if not QgsApplication.taskManager().addTask(self.job):
                    raise RuntimeError("Не вдалося запустити імпорт")
        except Exception as exc:
            job, self.job = self.job, None
            if job is not None:
                job.callback = None
                if isinstance(job, ImportTask):
                    job.disconnect_progress()
                job.cancel()
            dialog.busy(False)
            dialog.set_status(str(exc))

    def progress(self, job, value):
        if self.job is not job:
            return
        phase = "Читання і запис GeoPackage" if job.target else "Читання карти"
        self.stage_progress(job, min(85, int(value * 0.85)), phase)

    def stage_progress(self, job, value, phase):
        if self.dialog and self.job is job:
            self.dialog.set_progress_text(f"{phase} · {int(value)}%")

    def finished(self, job, success):
        if self.job is not job:
            return
        if success and not isinstance(job, LayerFinalizer):
            try:
                self.job = LayerFinalizer(
                    job, self.finished, self.stage_progress, self.iface.mapCanvas(),
                    self.dialog.zoom.isChecked(), self.dialog.sort_layers.isChecked())
                self.job.start()
            except Exception as exc:
                self.job = None
                self.dialog.busy(False)
                saved = getattr(job, "published", False)
                detail = f" Файл збережено у {job.target}" if saved else ""
                self.dialog.set_status(str(exc) + detail)
            return
        self.job = None
        dialog = self.dialog
        dialog.busy(False)
        timings = "; ".join(f"{name}: {value:.3f} с" for name, value in job.timings.items())
        maximum = getattr(job, "max_step", 0.0) * 1000
        QgsMessageLog.logMessage(
            f"Етапи імпорту: {timings}; найбільша порція GUI: {maximum:.1f} мс", TITLE)
        if not success:
            saved = getattr(job, "published", False)
            detail = f" Файл збережено у {job.target}" if saved else ""
            dialog.set_status((job.error or "Імпорт скасовано") + detail)
            return
        layers = job.layers
        report = job.report
        message = (f"{job.source.name} · Шарів: {len(layers)} · "
                   f"Об’єктів: {report['written']} · Пропущено: {report['skipped']}")
        if job.target is None:
            message += " · Тимчасові шари"
        for issue in report["issues"][:20]:
            QgsMessageLog.logMessage(str(issue), TITLE)
        if report["warnings"]:
            QgsMessageLog.logMessage(f"{job.source.name}: {dict(report['warnings'])}", TITLE)
        if not layers[0].crs().isValid():
            message += " · СК не задано. Призначте її у властивостях шарів."
        if report["skipped"]:
            self.iface.messageBar().pushWarning(TITLE, message)
        else:
            self.iface.messageBar().pushSuccess(TITLE, message)
        dialog.set_status()
        dialog.accept()
        if job.zoom_error:
            self.iface.messageBar().pushWarning(TITLE, f"Наближення недоступне. {job.zoom_error}")

    def cancel(self):
        if self.job:
            self.job.cancel()

    def stop(self):
        if self.dialog:
            self.dialog.stop_detection()
        if self.job is not None:
            job, self.job = self.job, None
            job.callback = None
            if isinstance(job, ImportTask):
                job.disconnect_progress()
            job.cancel()
            self.dialog.busy(False)
            self.dialog.set_status("Імпорт зупинено через зміну проєкту.")

    def unload(self):
        if self.action is None:
            return
        self.iface.unregisterCustomDropHandler(self.drop_handler)
        self.drop_handler.timer.stop()
        self.drop_handler.dropped.disconnect(self.open_dropped)
        self.drop_handler.deleteLater()
        self.drop_handler = None
        QgsProject.instance().cleared.disconnect(self.stop)
        self.stop()
        if self.dialog:
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None
        self.iface.removePluginVectorMenu(TITLE, self.help_action)
        self.help_action.triggered.disconnect(self.open_help)
        self.help_action.deleteLater()
        self.help_action = None
        self.iface.removePluginVectorMenu(TITLE, self.action)
        self.iface.removeToolBarIcon(self.action)
        self.action.triggered.disconnect(self.open_dialog)
        self.action.deleteLater()
        self.action = None
