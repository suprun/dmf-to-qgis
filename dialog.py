"""Modeless import dialog using native QGIS coordinate selection."""

from dataclasses import asdict
from html import escape
from pathlib import Path

from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsProject, QgsSettings
from qgis.gui import QgsProjectionSelectionDialog, QgsProjectionSelectionWidget
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QCursor
from qgis.PyQt.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QRadioButton, QSizePolicy, QStackedWidget,
    QStyle, QStyleOptionButton, QToolButton, QToolTip, QVBoxLayout, QWidget,
)

from .crs_detector import Detection, detect, parse_label
from .importer import CalculationOptions, DetectionTask, preview, target_signature


PREFIX = "dmf2qgis/"


def save_option(key, value):
    settings = QgsSettings()
    settings.setValue(PREFIX + key, value)
    settings.sync()


def precision_selector(key):
    box = QComboBox()
    for digits in range(7):
        box.addItem(str(digits), digits)
    box.addItem("Повна точність", None)
    box.setMinimumWidth(box.sizeHint().width())
    saved = QgsSettings().value(PREFIX + key, "3", type=str)
    choices = (*"0123456", "full")
    box.setCurrentIndex(choices.index(saved) if saved in choices else 3)
    box.currentIndexChanged.connect(
        lambda index: save_option(key, choices[index]))
    box.setToolTip("Кількість десяткових знаків XY для розрахунку. Геометрія не змінюється.")
    return box


class AttributeHelpIcon(QLabel):
    def enterEvent(self, event):
        super().enterEvent(event)
        QToolTip.showText(QCursor.pos(), self.toolTip(), self, self.rect())

    def leaveEvent(self, event):
        if QToolTip.text() == self.toolTip():
            QToolTip.hideText()
        super().leaveEvent(event)


def attribute_row(checkbox, explanation, experimental=False):
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    checkbox.setToolTip(explanation)
    layout.addWidget(checkbox)
    if experimental:
        marker = AttributeHelpIcon()
        marker.setFixedSize(16, 16)
        marker.setPixmap(QgsApplication.getThemeIcon("pluginExperimental.png").pixmap(16, 16))
        marker.setToolTip("Експериментальна функція")
        marker.setAccessibleName(marker.toolTip())
        layout.addWidget(marker)
    help_icon = AttributeHelpIcon()
    help_icon.setFixedSize(16, 16)
    help_icon.setPixmap(QgsApplication.getThemeIcon("mActionPropertiesWidget.svg").pixmap(16, 16))
    help_icon.setAccessibleName(checkbox.text())
    help_icon.setToolTip(explanation)
    layout.addWidget(help_icon)
    layout.addStretch()
    return row


class ImportDialog(QDialog):
    start = pyqtSignal()
    cancel = pyqtSignal()

    def __init__(self, parent, icon):
        super().__init__(parent)
        self.setWindowTitle("Імпорт .DMF файлів")
        self.setWindowIcon(icon)
        self.running = False
        self.current = None
        self.signature = None
        self.analysis = None
        self.detection = None
        self.manual = False
        self.setting_crs = False
        self.prefix = 0
        self.directory = QgsSettings().value(PREFIX + "directory", str(Path.home()), type=str)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.fields = QWidget()
        self.fields.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        form = QFormLayout(self.fields)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.fields)
        self.source = self.path_row(form, "Файл DMF", self.choose_source)
        self.info = QLabel("Виберіть карту у форматі DMF.")
        self.info.setWordWrap(True)
        self.info.setFixedHeight(self.fontMetrics().lineSpacing())
        self.info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        form.addRow("", self.info)
        self.crs = QgsProjectionSelectionWidget()
        self.crs.setOptionVisible(QgsProjectionSelectionWidget.CrsOption.CrsNotSet, True)
        self.crs.setNotSetText("Виберіть систему координат…")
        self.crs.setCrs(QgsCoordinateReferenceSystem())
        # Keep the inline empty choice separate from the selector catalogue.
        self.crs_button = self.crs.findChild(QToolButton)
        self.crs_button.clicked.disconnect()
        self.crs_button.clicked.connect(self.choose_crs)
        form.addRow("Система координат у QGIS", self.crs)
        self.hint = QLabel("Виберіть карту для перевірки системи координат.")
        self.hint.setWordWrap(True)
        self.hint.setFixedHeight(self.fontMetrics().lineSpacing() * 2)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        feedback_row = QWidget()
        feedback_layout = QHBoxLayout(feedback_row)
        feedback_layout.setContentsMargins(0, 0, 0, 0)
        feedback_layout.addWidget(self.hint, 1)
        self.suggestion = QPushButton("Застосувати")
        self.suggestion.setAutoDefault(False)
        self.suggestion.setFixedWidth(self.suggestion.sizeHint().width())
        policy = self.suggestion.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.suggestion.setSizePolicy(policy)
        self.suggestion.clicked.connect(self.on_suggestion)
        self.suggestion.hide()
        feedback_layout.addWidget(self.suggestion)
        form.addRow("", feedback_row)
        self.import_separator = QFrame()
        self.import_separator.setFrameShape(QFrame.Shape.HLine)
        self.import_separator.setFrameShadow(QFrame.Shadow.Sunken)
        form.addRow(self.import_separator)
        self.mode = QButtonGroup(self)
        mode_row = QWidget()
        mode_layout = QVBoxLayout(mode_row)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        for index, text in enumerate(("В тимчасові шари проекту", "Зберегти у GeoPackage")):
            button = QRadioButton(text)
            self.mode.addButton(button, index)
            mode_layout.addWidget(button)
        self.mode.buttonClicked.connect(self.mode_changed)
        selected = 1 if QgsSettings().value(PREFIX + "mode") == "gpkg" else 0
        self.mode.button(selected).setChecked(True)
        form.addRow("Спосіб імпорту", mode_row)
        self.mode_details = QStackedWidget()
        self.temporary_hint = QLabel(
            "Щоб зберегти дані після закриття проєкту, "
            "експортуйте тимчасові шари.")
        self.temporary_hint.setWordWrap(True)
        self.temporary_hint.setFixedHeight(self.fontMetrics().lineSpacing() * 2)
        self.temporary_hint.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.mode_details.addWidget(self.temporary_hint)
        self.target = self.path_row(None, "", self.choose_target, self.mode_details)
        self.output_row = self.target.parentWidget()
        self.mode_details.addWidget(self.output_row)
        details_height = max(
            self.temporary_hint.height(), self.output_row.sizeHint().height())
        self.mode_details.setFixedHeight(details_height)
        form.addRow("Файл GeoPackage", self.mode_details)
        self.output_label = form.labelForField(self.mode_details)
        self.output_label.setMinimumWidth(self.output_label.sizeHint().width())
        self.output_label.setFixedHeight(details_height)
        self.output_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.service_attributes = QCheckBox("Імпортувати службові атрибути DMF")
        # Existing profiles store the inverse option.
        self.service_attributes.setChecked(
            not QgsSettings().value(PREFIX + "skip_service_attributes", False, type=bool))
        self.service_attributes.toggled.connect(
            lambda checked: save_option("skip_service_attributes", not checked))
        form.addRow("", attribute_row(
            self.service_attributes,
            "<p>Додає технічні поля DMF з інформацією про вихідний шар, індекси "
            "об’єктів, кількість вершин і частин, службові прапорці, оригінальні дані "
            "атрибутів та діагностику імпорту.</p>"
            "<p>Вимкнення зменшує кількість стовпців і розмір файла. Геометрія, "
            "користувацькі параметри, висоти Z і текст таблиць зберігаються.</p>",
            experimental=True))
        self.calculated = QCheckBox("Імпортувати обчислювані атрибути DMF")
        self.calculated.setChecked(QgsSettings().value(PREFIX + "calculated", True, type=bool))
        self.calculated.toggled.connect(lambda checked: save_option("calculated", checked))
        form.addRow("", attribute_row(
            self.calculated,
            "<p>Додає площу, довжини, номери вершин і часові мітки відповідно до "
            "класифікатора DMF файлу.</p>"
            "<p>Точність координат визначає кількість десяткових знаків XY для "
            "обчислення площі та довжин. Вихідна геометрія залишається без змін.</p>",
            experimental=True))
        self.precisions = QWidget()
        precision_row = QHBoxLayout(self.precisions)
        option = QStyleOptionButton()
        option.initFrom(self.calculated)
        contents = self.calculated.style().subElementRect(
            QStyle.SubElement.SE_CheckBoxContents, option, self.calculated)
        precision_row.setContentsMargins(contents.left(), 0, 0, 0)
        self.area_precision = precision_selector("area_precision")
        self.length_precision = precision_selector("length_precision")
        precision_row.addWidget(QLabel("Точність координат (знаків після коми) для площі"))
        precision_row.addWidget(self.area_precision)
        precision_row.addWidget(QLabel("для довжин"))
        precision_row.addWidget(self.length_precision)
        precision_row.addStretch()
        self.precisions.setEnabled(self.calculated.isChecked())
        self.calculated.toggled.connect(self.precisions.setEnabled)
        form.addRow("", self.precisions)
        self.force_z = QCheckBox("Додавати атрибут висоти Z до таблиць всіх шарів")

        self.force_z.setChecked(QgsSettings().value(PREFIX + "force_z", False, type=bool))
        self.force_z.toggled.connect(lambda checked: save_option("force_z", checked))
        form.addRow("", attribute_row(
            self.force_z,
            "Додавати поле dmf_z до таблиць всіх шарів незалежно від налаштувань шару з DMF. \n"
            "Якщо вимкнено, поле створюється відповідно до класифікатора карти."))
        self.sort_layers = QCheckBox("Сортувати шари за типом геометрії після імпорту")

        self.sort_layers.setChecked(
            QgsSettings().value(PREFIX + "sort_layers_by_geometry", True, type=bool))
        self.sort_layers.toggled.connect(
            lambda checked: save_option("sort_layers_by_geometry", checked))
        form.addRow("", attribute_row(
            self.sort_layers,
            "Порядок зверху вниз — точки, лінії, полігони. \n"
            "У межах кожного типу шари впорядковуються за назвою за алфавітом."))
        self.zoom = QCheckBox("Наблизити до карти після імпорту")
        self.zoom.setChecked(QgsSettings().value(PREFIX + "zoom", True, type=bool))
        self.zoom.toggled.connect(lambda checked: save_option("zoom", checked))

        self.zoom.setEnabled(not self.running and self.crs.crs().isValid())
        self.crs.crsChanged.connect(self.crs_changed)
        form.addRow("", attribute_row(
            self.zoom, "Наблизити карту до меж імпортованих об’єктів після завершення імпорту."))
        self.footer_state = QStackedWidget()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setFixedHeight(self.fontMetrics().lineSpacing() * 2)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.footer_state.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.progress_page = QWidget()
        progress_layout = QGridLayout(self.progress_page)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        self.progress_text = QLabel()
        self.progress_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress_text.setTextFormat(Qt.TextFormat.PlainText)
        self.progress_text.setStyleSheet("color: white;")
        text_shadow = QGraphicsDropShadowEffect(self.progress_text)
        text_shadow.setColor(Qt.GlobalColor.black)
        text_shadow.setOffset(0, 0)
        text_shadow.setBlurRadius(3)
        self.progress_text.setGraphicsEffect(text_shadow)
        self.progress_text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.progress_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        progress_layout.addWidget(self.bar, 0, 0)
        progress_layout.addWidget(self.progress_text, 0, 0)
        self.footer_state.addWidget(self.progress_page)
        self.footer_state.setFixedHeight(max(
            self.status.height(), self.bar.sizeHint().height()))
        self.bar.setFixedHeight(self.footer_state.height())
        self.footer_state.hide()
        layout.addWidget(self.footer_state)
        buttons = QHBoxLayout()
        buttons.setSpacing(12)
        buttons.addStretch()
        self.help_button = QPushButton("Довідка")
        self.help_button.setIcon(QgsApplication.getThemeIcon("/mActionHelpContents.svg"))
        self.help_button.setAutoDefault(False)
        buttons.addWidget(self.help_button)
        self.submit = QPushButton("Імпортувати")
        self.submit.setIcon(QgsApplication.getThemeIcon("/mActionSharingImport.svg"))
        self.submit.setDefault(True)
        self.submit.setEnabled(False)
        self.submit.clicked.connect(self.start.emit)
        buttons.addWidget(self.submit)
        self.close_button = QPushButton("Скасувати")
        self.close_button.setIcon(QgsApplication.getThemeIcon("/mIconClose.svg"))
        for button in (self.help_button, self.submit, self.close_button):
            button.setMinimumSize(
                max(136, button.sizeHint().width() + 24),
                self.fontMetrics().height() + 20)
        self.close_button.setText("Закрити")
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        self.source.textChanged.connect(self.source_changed)
        self.source.editingFinished.connect(self.inspect)
        self.mode_changed()
        self.target.textChanged.connect(self.clear_status)
        self.setMinimumWidth(max(680, self.minimumSizeHint().width()))
        self.resize(720, self.sizeHint().height())

    @staticmethod
    def path_row(form, title, handler, parent=None):
        container = QWidget(parent)
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit()
        button = QPushButton("Огляд…")
        button.setAutoDefault(False)
        button.setIcon(QgsApplication.getThemeIcon("/mActionFileOpen.svg"))
        button.clicked.connect(handler)
        row.addWidget(edit)
        row.addWidget(button)
        if form is not None:
            form.addRow(title, container)
        return edit

    def crs_changed(self, crs):
        self.zoom.setEnabled(not self.running and crs.isValid())
        if not self.setting_crs:
            self.manual = True
            self.prefix = 0
            self.show_detection()
        self.set_status()
        self.update_ready()

    def set_crs(self, crs, prefix=0):
        self.setting_crs = True
        try:
            self.crs.setCrs(crs)
        finally:
            self.setting_crs = False
        self.manual = False
        self.prefix = prefix
        self.zoom.setEnabled(not self.running and self.crs.crs().isValid())
        self.update_ready()

    def show_detection(self):
        result = self.detection
        if not result:
            return
        colour, title = {
            "detected": ("#239460", "СК визначено автоматично"),
            "probable": ("#c58a14", "Імовірна СК"),
            "conflict": ("#d35248", "Суперечність"),
            "unknown": ("#d35248", "СК не визначено"),
        }[result.status]
        if result.epsg:
            title += f" · EPSG:{result.epsg}"
        detail = result.reason
        if not result.epsg and not self.crs.crs().isValid():
            detail += " Виберіть СК вручну для імпорту."
        offer = result.status == "probable" and (
            self.crs.crs().authid() != f"EPSG:{result.epsg}" or result.prefix != self.prefix)
        tooltip = f"{title}. {detail}"
        if self.prefix or (offer and result.prefix):
            metres = f"{self.prefix or result.prefix:,}".replace(",", " ")
            detail = (f"Під час імпорту від E буде віднято {metres} м." if self.prefix
                      else f"Підтвердьте віднімання {metres} м від E.")
            tooltip += f" {detail}"
        self.hint.setText(f'<span style="color:{colour}">●</span> '
                          f'<b>{title}</b>. {escape(detail)}')
        self.hint.setToolTip(tooltip)
        self.suggestion.setVisible(offer)
        if offer:
            text = f"Застосувати EPSG:{result.epsg}"
            if result.prefix:
                text += f" і відняти {result.prefix:,} м від E"
            self.suggestion.setText("Застосувати")
            self.suggestion.setToolTip(text.replace(",", " "))

    def on_suggestion(self):
        if self.analysis:
            self.stop_detection()
        elif self.detection and self.detection.status == "probable":
            result = self.detection
            self.set_crs(QgsCoordinateReferenceSystem(f"EPSG:{result.epsg}"), result.prefix)
            self.show_detection()

    def stop_detection(self):
        if self.analysis:
            task, self.analysis = self.analysis, None
            task.callback = None
            task.cancel()
            self.finish_detection(Detection("unknown", "Перевірку СК скасовано."))

    def analysis_finished(self, task):
        if task is self.analysis:
            self.analysis = None
            self.finish_detection(task.result)

    def analysis_progress(self, percent):
        if self.analysis is not None and self.sender() is self.analysis:
            self.set_progress_text(f"Перевірка СК · {int(percent)}%")

    def finish_detection(self, result):
        if result.epsg:
            crs = QgsCoordinateReferenceSystem(f"EPSG:{result.epsg}")
            if not crs.isValid():
                result = Detection("unknown", f"У QGIS недоступна СК EPSG:{result.epsg}.")
            elif result.status == "detected" and not self.manual:
                self.set_crs(crs)
        self.detection = result
        self.show_detection()
        self.update_ready()
        self.update_footer()

    def selected_mode(self):
        return "gpkg" if self.mode.checkedId() == 1 else "memory"

    def mode_changed(self, button=None):
        persistent = self.selected_mode() == "gpkg"
        self.mode_details.setCurrentIndex(1 if persistent else 0)
        self.output_label.setText("Файл GeoPackage" if persistent else "")
        save_option("mode", self.selected_mode())
        self.set_status()

    def update_ready(self):
        self.submit.setEnabled(
            not self.running and self.current is not None and self.detection is not None
            and self.analysis is None and self.crs.crs().isValid())

    def clear_status(self):
        self.set_status()

    def set_progress_text(self, text):
        self.progress_text.setText(text)
        self.bar.setToolTip(text)
        self.progress_page.setToolTip(text)

    def set_status(self, text=""):
        self.status.setText(text)
        self.status.setToolTip(text)
        self.set_progress_text(text)
        self.update_footer()

    def update_footer(self):
        active = self.running or self.analysis is not None or bool(self.status.text())
        was_hidden = self.footer_state.isHidden()
        was_compact = self.isVisible() and self.height() <= self.sizeHint().height()
        if self.running or self.analysis is not None:
            self.footer_state.setCurrentWidget(self.progress_page)
        elif self.status.text():
            self.footer_state.setCurrentWidget(self.status)
        self.footer_state.setVisible(active)
        if was_hidden == active and was_compact:
            self.layout().activate()
            self.resize(self.width(), self.sizeHint().height())

    def choose_crs(self):
        selector = QgsProjectionSelectionDialog(self)
        try:
            selector.setShowNoProjection(False)
            if hasattr(selector, "setRequireValidSelection"):
                selector.setRequireValidSelection()
            if self.crs.crs().isValid():
                selector.setCrs(self.crs.crs())
            if (selector.exec() == QDialog.DialogCode.Accepted
                    and selector.crs().isValid()):
                self.crs.setCrs(selector.crs())
        finally:
            selector.deleteLater()

    def choose_source(self):
        value, _ = QFileDialog.getOpenFileName(
            self, "Відкрити карту DMF", self.directory, "DMF (*.dmf *.DMF)")
        if value:
            self.select_source(value)

    def select_source(self, value):
        if self.source.text() == value:
            self.source_changed()
        self.source.setText(value)
        self.inspect()

    def choose_target(self):
        value, _ = QFileDialog.getSaveFileName(
            self, "Файл GeoPackage", self.target.text() or self.directory,
            "GeoPackage (*.gpkg)", options=QFileDialog.Option.DontConfirmOverwrite)
        if value:
            self.target.setText(value if value.lower().endswith(".gpkg") else value + ".gpkg")

    def ask_overwrite(self, target):
        title = "Файл GeoPackage уже існує"
        message = f"{title}.\n{target}\n\nУсі шари цього файла буде замінено."
        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle(title)
        warning.setTextFormat(Qt.TextFormat.PlainText)
        warning.setText(message)
        overwrite = warning.addButton("Перезаписати файл", QMessageBox.ButtonRole.AcceptRole)
        cancel = warning.addButton("Скасувати", QMessageBox.ButtonRole.RejectRole)
        warning.setDefaultButton(cancel)
        warning.setEscapeButton(cancel)
        warning.exec()
        confirmed = warning.clickedButton() == overwrite
        warning.deleteLater()
        return confirmed

    def select_target_name(self):
        self.target.setFocus()
        text = self.target.text()
        path = Path(text.strip())
        self.target.setSelection(text.rfind(path.name), len(path.stem))

    def source_changed(self):
        self.stop_detection()
        self.current = None
        self.detection = None
        self.set_crs(QgsCoordinateReferenceSystem())
        self.hint.clear()
        self.suggestion.hide()
        self.info.clear()
        self.info.setToolTip("")
        self.hint.setToolTip("")
        self.set_status()
        self.update_ready()

    def inspect(self):
        path = Path(self.source.text().strip())
        if not self.source.text().strip():
            return
        try:
            if not path.is_file() or path.suffix.lower() != ".dmf":
                raise ValueError("Виберіть наявний файл .dmf")
            info = path.stat()
            signature = (info.st_size, info.st_mtime_ns)
            if self.current == path:
                if self.signature == signature:
                    return
                self.source_changed()
            version, count, crs = preview(path)
        except Exception as exc:
            self.source_changed()
            self.submit.setEnabled(False)
            self.set_status(str(exc))
            return
        self.current = path
        self.signature = signature
        self.directory = str(path.parent)
        self.info.setText(f"Версія DMF {version}  ·  Об’єктів: {count}  ·  СК в файлі: "
                          f"{escape(crs) or 'не вказано'}")
        self.info.setToolTip(self.info.text())
        self.target.setText(str(path.with_suffix(".gpkg")))
        self.set_status()
        if not parse_label(crs):
            self.finish_detection(detect(crs, None))
            return
        self.submit.setEnabled(False)
        self.hint.setText("Перевірка координат об’єктів…")
        self.suggestion.setText("Скасувати")
        self.suggestion.setToolTip("Скасувати перевірку СК")
        self.suggestion.show()
        self.analysis = DetectionTask(path, self.analysis_finished)
        self.set_progress_text("Перевірка СК · 0%")
        self.bar.setValue(0)
        self.update_footer()
        self.analysis.progressChanged.connect(self.analysis_progress)
        if not QgsApplication.taskManager().addTask(self.analysis):
            self.analysis = None
            self.finish_detection(Detection("unknown", "Не вдалося запустити перевірку СК."))

    def parameters(self):
        previous = self.signature if self.current else None
        self.inspect()
        if previous and self.signature != previous:
            self.set_status("Файл DMF змінився. Перевірте нові параметри імпорту.")
            return None
        if self.running or self.current is None or self.analysis:
            return None
        crs = self.crs.crs()
        if not crs.isValid():
            raise ValueError("Виберіть систему координат для імпорту.")
        auth = crs.authid()
        selected = int(auth[5:]) if auth.startswith("EPSG:") and auth[5:].isdigit() else None
        if self.prefix and selected != self.detection.epsg:
            raise ValueError("СК змінилась. Виберіть систему координат повторно.")
        if self.detection.prefix and selected == self.detection.epsg and not self.prefix:
            raise ValueError("Для цієї СК підтвердьте зняття зонального префікса кнопкою вище.")
        target = None
        confirmed = None
        if self.selected_mode() == "gpkg":
            target = Path(self.target.text().strip()).absolute()
            if target.suffix.lower() != ".gpkg":
                raise ValueError("Вкажіть шлях до файла .gpkg")
            confirmed = target_signature(target)
            if confirmed is not None:
                if not self.ask_overwrite(target):
                    self.select_target_name()
                    return None
                resolved = target.resolve()
                for layer in QgsProject.instance().mapLayers().values():
                    source = layer.source().split("|", 1)[0]
                    if source.lower().endswith(".gpkg") and Path(source).resolve() == resolved:
                        self.select_target_name()
                        raise ValueError("GeoPackage відкритий у проєкті. Видаліть його шари "
                                         "з проєкту або змініть назву файла.")
        QgsSettings().setValue(PREFIX + "directory", self.directory)
        report = dict(asdict(self.detection), selected_epsg=selected,
                      applied_prefix=self.prefix, manual=self.manual)
        return self.current, target, crs.toWkt(), report, confirmed

    def calculation_options(self):
        return CalculationOptions(self.calculated.isChecked(), self.area_precision.currentData(),
                                  self.length_precision.currentData())

    def busy(self, running):
        self.running = running
        self.fields.setEnabled(not running)
        self.update_ready()
        if running:
            self.set_status()
        self.close_button.setText("Скасувати" if running else "Закрити")
        self.close_button.setEnabled(True)
        self.bar.setValue(0)
        self.zoom.setEnabled(not running and self.crs.crs().isValid())
        self.update_footer()

    def reject(self):
        self.stop_detection()
        if self.running:
            self.set_status("Скасування імпорту…")
            self.close_button.setEnabled(False)
            self.cancel.emit()
        else:
            super().reject()
