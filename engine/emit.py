"""Transaction-list -> module-level stimulus rendering (Layer 3).

Two varieties, selected by dest_tb.yaml's "variety" field:
  - "file":     a text/hex stimulus file the target TB loads (e.g. $readmemh).
  - "sequence": a UVM sequence class the target TB's agent drives directly.

The engine itself has no notion of which subsystem it is rendering for --
that all comes from Layer 3.
"""
import pathlib

import jinja2

DEFAULT_TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "templates"


def _render_hex(value, width=None):
    """value is either a plain int (a field that read fully-defined 0/1 bits)
    or a 0/1/x/z bit string (a field that read X/Z somewhere in a real
    capture -- see extract.py's _apply_transform). A bit string is rendered
    one nibble at a time; a nibble containing any x/z bit renders as '0'
    (by request -- the destination format here wants a concrete digit for
    an undefined field rather than a literal 'x'/'z' character)."""
    if isinstance(value, int):
        return f"{value:0{width}x}" if width else f"{value:x}"

    bits = value
    pad = (-len(bits)) % 4
    bits = "0" * pad + bits
    digits = []
    for k in range(0, len(bits), 4):
        nibble = bits[k:k + 4]
        if all(c in "01" for c in nibble):
            digits.append(format(int(nibble, 2), "x"))
        else:
            digits.append("0")
    hexstr = "".join(digits)
    if width and len(hexstr) < width:
        hexstr = hexstr.rjust(width, "0")
    return hexstr


def emit_file(transactions, dest_tb, out_path):
    target = dest_tb["target"]
    if target["format"] == "hex32_addressed":
        return _emit_file_addressed(transactions, target, out_path)
    if target["format"] == "hex_bytes_addressed":
        return _emit_file_bytes_addressed(transactions, target, out_path)
    if target["format"] == "multi_record":
        return _emit_file_multi_record(transactions, target, out_path)
    return _emit_file_flat(transactions, target, out_path)


def _emit_file_flat(transactions, target, out_path):
    """One field, written in capture order. Only correct when capture order
    already matches the destination's expected load order."""
    fmt = target["format"]
    field = target["field"]

    width = {"hex8": 2, "hex32": 8}[fmt]
    lines = []
    for txn in transactions:
        value = txn["fields"].get(field)
        if value is None:
            continue
        lines.append(_render_hex(value, width))

    pathlib.Path(out_path).write_text("\n".join(lines) + ("\n" if lines else ""))
    return len(lines)


def _emit_file_addressed(transactions, target, out_path):
    """Address-indexed $readmemh output: deduplicates by word index and emits
    '@<word_index>' directives across gaps, so capture order (e.g. a dynamic
    fetch trace with branches/loops) doesn't need to match address order."""
    addr_field = target["address_field"]
    data_field = target["data_field"]
    word_size = target["word_size_bytes"]

    by_word_index = {}
    for txn in transactions:
        addr, data = txn["fields"].get(addr_field), txn["fields"].get(data_field)
        if addr is None or data is None:
            continue
        by_word_index[addr // word_size] = data

    lines = []
    prev_index = None
    for index in sorted(by_word_index):
        if prev_index is None or index != prev_index + 1:
            lines.append(f"@{index:x}")
        lines.append(f"{by_word_index[index]:08x}")
        prev_index = index

    pathlib.Path(out_path).write_text("\n".join(lines) + ("\n" if lines else ""))
    return len(by_word_index)


def _emit_file_bytes_addressed(transactions, target, out_path):
    """Byte-addressed, byte-per-line $readmemh output (little-endian):
    matches destination TBs whose memory model is a byte array (e.g.
    core-v-verif's uvml_mem-loaded instruction memory) rather than a word
    array, so the generated file can directly replace the original test's
    hex file with no other TB changes."""
    addr_field = target["address_field"]
    data_field = target["data_field"]
    width = target["data_width_bytes"]

    by_byte_addr = {}
    for txn in transactions:
        addr, data = txn["fields"].get(addr_field), txn["fields"].get(data_field)
        if addr is None or data is None:
            continue
        for i in range(width):
            by_byte_addr[addr + i] = (data >> (8 * i)) & 0xFF

    lines = []
    prev_addr = None
    for a in sorted(by_byte_addr):
        if prev_addr is None or a != prev_addr + 1:
            lines.append(f"@{a:x}")
        lines.append(f"{by_byte_addr[a]:02x}")
        prev_addr = a

    pathlib.Path(out_path).write_text("\n".join(lines) + ("\n" if lines else ""))
    return len(by_byte_addr)


def _emit_file_multi_record(transactions, target, out_path):
    """Fixed-width multi-field records with optional lane fan-out: each
    transaction renders as `lane_count` output lines (1 by default), each
    line rendering `fields` in order. A field is either a literal `const`
    (already-formatted by the author, e.g. for a value this pipeline stage
    can't observe) or `from` a Layer 2 field, hex-rendered -- optionally
    indexed by the current lane if the Layer 2 field came from a `lanes`
    transform. Unlike the addressed formats, this does not deduplicate or
    reorder by address: it's for destinations expecting a specific column
    layout (e.g. a DPI unit-test input file), not a memory image."""
    header = target.get("header")
    separator = target.get("separator")
    lane_count = target.get("lane_count", 1)
    field_specs = target["fields"]

    def render_field(spec, txn, lane_idx):
        if "const" in spec:
            return spec["const"]
        value = txn["fields"].get(spec["from"])
        if spec.get("lane"):
            value = value[lane_idx]
        return _render_hex(value, spec.get("width"))

    lines = []
    if header:
        lines.append(header)
    for i, txn in enumerate(transactions):
        if i > 0 and separator:
            lines.append(separator)
        for lane_idx in range(lane_count):
            lines.append(" ".join(render_field(spec, txn, lane_idx) for spec in field_specs))

    pathlib.Path(out_path).write_text("\n".join(lines) + ("\n" if lines else ""))
    return len(transactions) * lane_count


def emit_sequence(transactions, dest_tb, out_path, template_dir=None):
    target = dest_tb["target"]
    message_end_read_address = target.get("message_end_read_address")
    message_count = sum(
        (txn["fields"] if isinstance(txn, dict) else txn.fields)[target["opcode_field"]] == 4
        and (txn["fields"] if isinstance(txn, dict) else txn.fields)[target["address_field"]]
        == message_end_read_address
        for txn in transactions
    ) if message_end_read_address is not None else None
    template_dir = pathlib.Path(template_dir or DEFAULT_TEMPLATE_DIR)

    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(template_dir)),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template(target["template"])
    rendered = template.render(
        subsystem=dest_tb["subsystem"],
        sequence_class=target["sequence_class"],
        item_class=target.get("item_class"),
        field_map=target.get("field_map", {}),
        target=target,
        transactions=transactions,
        message_count=message_count,
    )
    pathlib.Path(out_path).write_text(rendered)
    return len(transactions)


def emit(transactions, dest_tb, out_path, template_dir=None):
    variety = dest_tb["variety"]
    if variety == "file":
        return emit_file(transactions, dest_tb, out_path)
    if variety == "sequence":
        return emit_sequence(transactions, dest_tb, out_path, template_dir)
    raise ValueError(f"unknown variety: {variety!r}")
