"""Streaming reader for the observed DMF 1.10 and 1.15 layouts."""

import math
import re
import struct
import zlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

if __package__:
    from .dmf_attributes import aliases, read_values
    from .dmf_calculations import CalculationOptions, calculate, formulas
else:
    from dmf_attributes import aliases, read_values
    from dmf_calculations import CalculationOptions, calculate, formulas


UINT = struct.Struct("<I")
INT = struct.Struct("<i")
VERTEX = struct.Struct("<IQHQHQH")
MAX_BLOCK = 256 * 1024 * 1024


class FormatError(ValueError):
    """Invalid or unsupported DMF data."""


@dataclass(frozen=True)
class Layer:
    index: int
    name: str
    flags: int
    kind: int
    code: int
    mask: bytes = b""

    def exports(self, index):
        byte, bit = divmod(index + 10, 8)
        return 0 <= byte < len(self.mask) and bool(self.mask[byte] & (1 << bit))

    @property
    def export_z(self):
        return self.exports(-2)


@dataclass(frozen=True)
class Parameter:
    index: int
    name: str
    kind: int
    code: int
    number_format: str = ""


@dataclass
class Record:
    index: int
    offset: int
    data: bytes

    @property
    def layer_index(self):
        return INT.unpack_from(self.data, 18)[0]

    @property
    def flags(self):
        return UINT.unpack_from(self.data, 26)[0]

    @property
    def count(self):
        return UINT.unpack_from(self.data, 6)[0]

    @property
    def start(self):
        return 54 + UINT.unpack_from(self.data, 50)[0]

    def check(self):
        if len(self.data) < 54 or UINT.unpack_from(self.data, 2)[0] != 44:
            raise FormatError("Невідомий заголовок об’єкта")
        if self.start + self.count * VERTEX.size > len(self.data):
            raise FormatError("Вершини виходять за межі запису")
        if not self.count:
            raise FormatError("Порожній об’єкт")

    def parts(self):
        parts = [[]]
        raw = memoryview(self.data)[self.start:self.start + self.count * 34]
        for _, ym, ye, xm, xe, zm, ze in VERTEX.iter_unpack(raw):
            x, y = extended(xm, xe), extended(ym, ye)
            if x == y == -2684354.56:
                parts.append([])
            else:
                parts[-1].append((x, y, extended(zm, ze)))
        if not any(parts):
            raise FormatError("Відсутні координати між роздільниками")
        return parts


def extended(mantissa, exponent):
    """Convert explicit-integer-bit x87 Extended to binary64."""
    power = exponent & 0x7FFF
    if power == 0x7FFF or (power and mantissa < 1 << 63):
        raise FormatError("Некоректне число Extended")
    if not mantissa:
        return 0.0
    try:
        return math.ldexp(-mantissa if exponent & 0x8000 else mantissa,
                          max(1, power) - 16446)
    except OverflowError as exc:
        raise FormatError("Extended поза діапазоном Float64") from exc


def chunks(stream, compressed):
    decoder = zlib.decompressobj() if compressed else None
    for chunk in iter(lambda: stream.read(65536), b""):
        if not decoder:
            yield chunk
            continue
        while chunk:
            yield decoder.decompress(chunk, 262144)
            if decoder.unused_data:
                raise FormatError("Зайві дані після zlib")
            chunk = decoder.unconsumed_tail
    if decoder and not decoder.eof:
        raise FormatError("Обірваний потік zlib")


class Blocks:
    def __init__(self, source):
        self.source = iter(source)
        self.buffer = bytearray()
        self.cursor = self.offset = 0

    def take(self, size, *, discard=False):
        if size > MAX_BLOCK:
            raise FormatError(f"Завеликий блок на позиції {self.offset}")
        if len(self.buffer) - self.cursor < size:
            del self.buffer[:self.cursor]
            self.cursor = 0
            while len(self.buffer) < size:
                chunk = next(self.source, None)
                if chunk is None:
                    raise FormatError(f"Обірваний блок на позиції {self.offset}")
                self.buffer.extend(chunk)
        self.cursor += size
        self.offset += size
        if not discard:
            return self.buffer[self.cursor - size:self.cursor]

    def block(self):
        return self.take(UINT.unpack(self.take(4))[0])

    def skip_block(self):
        self.take(UINT.unpack(self.take(4))[0], discard=True)

    def finish(self):
        if self.cursor != len(self.buffer) or any(self.source):
            raise FormatError("Надлишкові дані після останнього об’єкта")


def parameter_mask(data, font, end):
    """The first bit corresponds to fixed parameter -10."""
    if font >= end:
        return b""
    after_font = font + 1 + data[font]
    mask = after_font + 8
    if mask > end:
        return b""
    size = UINT.unpack_from(data, after_font + 4)[0]
    return bytes(data[mask:mask + size]) if size <= end - mask else b""


def parameter_format(data, font, end):
    """The format is a length-prefixed string 12 bytes after the font name."""
    if font >= end:
        return ""
    pos = font + 1 + data[font] + 12
    if pos >= end or pos + 1 + data[pos] > end:
        return ""
    return data[pos + 1:pos + 1 + data[pos]].decode("cp1251", "replace")


def classifier(data, *, parameters=False):
    if len(data) < 17:
        raise FormatError("Неповний класифікатор")
    size, last, _, index = struct.unpack_from("<IIIi", data)
    pos = size + 4
    items = {}
    while pos + 4 <= len(data):
        end = pos + 4 + UINT.unpack_from(data, pos)[0]
        pos += 4
        if end > len(data) or pos + 40 > end or pos + 40 + data[pos + 39] > end:
            raise FormatError("Пошкоджений запис класифікатора")
        index += 1
        font = pos + 40 + data[pos + 39]
        name = data[pos + 40:font].decode("cp1251", "replace")
        kind = data[pos + 3]
        code = INT.unpack_from(data, pos + 4)[0]
        if parameters:
            items[index] = Parameter(index, name, kind, code, parameter_format(data, font, end))
        else:
            items[index] = Layer(index, name, data[pos], kind, code, parameter_mask(data, font, end))
        pos = end
    if pos != len(data) or index != last:
        raise FormatError("Невідповідність кількості шарів")
    return items


class Map:
    """Use as a context manager. Offsets start at the uncompressed payload."""

    def __init__(self, path, *, force_z=False, calculations=CalculationOptions(), drawing=None):
        self.path = Path(path)
        self.drawing = drawing
        self.force_z = force_z
        self.calculations = calculations

    def __enter__(self):
        self.file = self.path.open("rb")
        try:
            header = self.file.read(32)
            match = re.fullmatch(rb"DMF +Version (1\.10|1\.15) ([ C])  \x1a", header)
            if not match or len(header) != 32:
                raise FormatError("Невідома сигнатура або версія DMF")
            self.version = match[1].decode()
            self.compressed = match[2] == b"C"
            self.blocks = Blocks(chunks(self.file, self.compressed))
            info = self.blocks.block()
            if len(info) != 1166:
                raise FormatError("Невідома структура параметрів карти")
            self.count = UINT.unpack_from(info, 10)[0]
            self.crs = info[911:911 + info[910]].decode("cp1251", "replace").strip()
            layers = self.blocks.block()
            self.layers = classifier(layers)
            # The parameter dictionary uses the same length-prefixed records as layers.
            dictionary = self.blocks.block()
            self.parameters = {}
            self.dictionary_error = False
            if dictionary:
                try:
                    self.parameters = classifier(dictionary, parameters=True)
                except FormatError:
                    self.dictionary_error = True
            height = self.parameters.get(-2)
            self.z_step = Decimal("0.1" if height and height.number_format in ("0.0", "0.#")
                                  else "0.01")
            self.aliases = aliases(self.parameters)
            self.active = {}
            if self.calculations.enabled:
                self.rules = formulas(self.parameters)
                self.rules.update({i: (i, None) for i in (-10, -9, -1, 0)})
            if self.drawing is None:
                self.blocks.skip_block()
            else:
                self.drawing.read(info, layers, dictionary, self.blocks.block())
            if self.version == "1.15":
                self.blocks.skip_block()
            return self
        except BaseException:
            self.file.close()
            raise

    def values(self, record, notes, label=None, parts=None, shape=None):
        if self.dictionary_error and record.start > 54:
            notes.append("attribute_dictionary")
        values = read_values(record.data[54:record.start], self.parameters, notes)
        if label and self.calculations.enabled:
            layer = self.layers[record.layer_index]
            if layer.index not in self.active:
                self.active[layer.index] = {
                    i: rule for i, rule in self.rules.items() if layer.exports(i)}
            active = self.active[layer.index]
            if active:
                try:
                    derived = calculate(record, label, parts, shape, self.calculations, active)
                except InvalidOperation:
                    notes.append("calculation_range")
                else:
                    for name, value in derived.items():
                        values.setdefault(name, value)
        if label and (self.force_z or self.layers[record.layer_index].export_z):
            low = high = parts[0][0][2]
            for part in parts:
                for _, _, z in part:
                    if z < low:
                        low = z
                    elif z > high:
                        high = z
            value = low if low == high else (low + high) / 2
            # Large Float64 values already have no fractional digits.
            if abs(value) < 1e16:
                value = float(Decimal(str(value)).quantize(self.z_step, rounding=ROUND_HALF_UP))
            values["dmf_z"] = value
        return values

    def __iter__(self):
        for index in range(1, self.count + 1):
            yield Record(index, self.blocks.offset, self.blocks.block())
        self.blocks.finish()

    def __exit__(self, *args):
        self.file.close()
