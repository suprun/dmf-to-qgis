"""DMF object parameters. Keep the original bytes in dmf_attrs."""

import re


PARAMETER = re.compile(rb"\x01(-?\d{1,10})\x03([^\x01\x02\x03]*)\x02")
LABEL_NUMBER = re.compile(rb"[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?")
TABLE_FIELD = "dmf_table"


def column(index):
    return f"p_neg_{-index}" if index < 0 else f"p_{index}"


def aliases(parameters):
    names = {column(i): f"[{i}] {item.name}" for i, item in parameters.items()
             if item.name}
    names[TABLE_FIELD] = "Вміст таблиці DMF"
    names["dmf_z"] = "Висота Z"
    names["dmf_area"] = names.get("p_0", "[0] Area")
    names["dmf_length"] = names.get("p_neg_1", "[-1] Length")
    names.setdefault("p_neg_10", "[-10] Line Length[N]")
    names.setdefault("p_neg_9", "[-9] Point Number[N]")
    return names


def without_label(raw):
    """Only strip a complete DMF placement block, never ordinary XYZ text."""
    if b"\x05X" not in raw:
        return raw
    value, *tokens = raw.split(b"\x05")
    tags = b"".join(token[:1] for token in tokens)
    if tags not in (b"XYZOL", b"XYZOLC", b"XYZOLS", b"XYZOLSC"):
        return raw
    if not all(LABEL_NUMBER.fullmatch(n) for token in tokens for n in token[1:].split(b"|")):
        return raw
    return value


def text_value(raw, kind, notes):
    if b"\0" in raw:
        notes.append("attribute_nul")
        raw = raw.replace(b"\0", b"\\x00")
    if raw.isascii():
        return raw.decode("ascii")
    # Type 11 is UTF-8. Other text types can also contain UTF-8 annotations.
    try:
        decoded = raw.decode("utf8")
        if kind == 11 or len(decoded) > 1 or b"\x98" in raw:
            return decoded
    except UnicodeDecodeError:
        if kind == 11:
            notes.append("attribute_encoding")
    try:
        return raw.decode("cp1251")
    except UnicodeDecodeError:
        notes.append("attribute_encoding")
        return raw.decode("cp1251", "backslashreplace")


def read_values(raw, parameters, notes):
    """Read actual values regardless of the layer's export mask or formulas."""
    values = {}
    if not raw:
        return values
    if raw.startswith(b"COLS "):
        table, start, tail = raw.partition(b"\x01")
        _, separator, body = table.partition(b"\x07")
        if not separator:
            notes.append("attribute_table")
        elif body:
            values[TABLE_FIELD] = text_value(body, None, notes)
        raw = start + tail
    pos = 0
    for match in PARAMETER.finditer(raw):
        if pos != match.start():
            notes.append("attribute_fragment")
        pos = match.end()
        value = without_label(match[2])
        if not value:
            continue
        index = int(match[1])
        name = column(index)
        if name in values:
            notes.append("attribute_duplicate")
            continue
        parameter = parameters.get(index)
        if parameter is None:
            notes.append("attribute_unknown")
        values[name] = text_value(value, parameter.kind if parameter else None, notes)
    if pos != len(raw):
        notes.append("attribute_fragment")
    return values
