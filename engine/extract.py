"""FSDB -> transaction-list extraction.

Pipeline: FSDB (captured chip/core-level waveform) --fsdb2vcd--> VCD -->
filtered by Layer 1 (config.yaml) --> decoded into transactions by Layer 2
(protocol.yaml). Nothing in this module is subsystem- or protocol-specific;
all of that lives in the YAML.

Qualifying conditions are evaluated at every edge (rising by default; see
config.yaml's clock_edge) of Layer 1's declared clock, not just at
qualifier-signal transition times: a bus can hold its qualifier signals
asserted across many consecutive cycles (e.g. OBI's back-to-back pipelined
fetch, discovered empirically on CV32E40P -- its prefetch buffer bursts
continuous fetch requests without req ever deasserting between them), and
each such cycle is a distinct transaction. Sampling only at signal-
transition times would silently collapse an entire multi-cycle burst into
a single captured transaction.

Two Layer 2 qualifier shapes are supported:
  - single-phase: request and response are the same bus event (e.g.
    TileLink-UL's valid+ready) -- fields are sampled at that one edge.
  - two-phase: request and response are separated in time and may be
    pipelined (e.g. OBI: address handshake now, data response some cycles
    later, with the next request possibly already in flight) -- request-
    and response-phase fields are FIFO-paired across two independent
    per-cycle qualifying streams.

A field's sampled integer may optionally go through a Layer 2 "transform"
(mask / lookup / lanes) before becoming the field's value -- see
schemas/protocol.schema.json and _apply_transform() below.

A chip-level capture can have fields that read X (undefined) --
either simulation warm-up (before the pipeline has real data in it yet) or a
genuine per-instruction "don't care" (e.g. a GPR-index field an instruction
that doesn't use GPR-indexed addressing simply never drives), as seen
in practice. X is preserved
as a 0/1/x/z bit string through _apply_transform rather than collapsed to
None, so it survives into the final hex rendering -- matching what a real
$fscanf %h read of that same value out of a hex file would itself produce,
since Verilog's own hex readers are 4-state-aware. Only the qualifier and
filter roles (_bin_to_int, _qualifying_cycles) still collapse X to "does
not match" -- an unknown value should never make an unrelated bus event
qualify or match a filter, so that collapse is the intentional, safe
behavior there, not a limitation to fix.
"""
import collections
import shutil
import subprocess

from .vcd_parse import parse_vcd

DEFAULT_FSDB2VCD = "fsdb2vcd"


def fsdb_to_vcd(fsdb_path, vcd_path, fsdb2vcd_bin=None, scopes=None, bt=None, et=None):
    """Convert a captured FSDB to VCD using Verdi's fsdb2vcd utility.

    A chip/core-level FSDB can hold every signal in the design; fsdb2vcd
    loads the whole thing into memory before filtering, which can exceed a
    session's memory budget even when Layer 1 only needs a handful of
    signals under one small subtree (the cost grows with the converted
    scope -- fsdb2vcd's work scales with total signal count in that scope,
    not with what config.yaml actually asked for).

    `scopes`, if given, is a list of {"path": "/a/b/c", "level": N}
    dicts (config.yaml's optional `fsdb_scope`) restricting extraction to
    those subtrees via fsdb2vcd's own `-s <path> -level <n>` scoping --
    which limits the converted scope, and cheaper than a full-chip
    conversion when it applies. Path must be slash-separated (fsdb2vcd's
    own hierarchy syntax), NOT the dot-separated form used in hier_path.
    Omit for the previous, unscoped behavior (still correct, just heavier
    on a large capture).

    `bt`/`et`, if given, are fsdb2vcd's own `-bt`/`-et` time-window
    strings (e.g. "1000ns", "5us" -- unit defaults to ns if omitted),
    restricting the conversion to a slice of simulation time instead of
    the whole run. This is a per-invocation choice about which portion of
    THIS capture you care about right now (a debug session, a specific
    test phase), not a fixed property of the subsystem -- unlike
    `fsdb_scope`, it is not read from config.yaml; the CLI takes it
    directly as --bt/--et.
    """
    binpath = fsdb2vcd_bin or shutil.which("fsdb2vcd") or DEFAULT_FSDB2VCD
    cmd = [binpath, str(fsdb_path), "-o", str(vcd_path)]
    for scope in scopes or []:
        cmd += ["-s", scope["path"], "-level", str(scope["level"])]
    if bt is not None:
        cmd += ["-bt", str(bt)]
    if et is not None:
        cmd += ["-et", str(et)]
    subprocess.run(cmd, check=True, capture_output=True)


def _bin_to_int(value):
    if value is None:
        return None
    v = value.lower()
    if "x" in v or "z" in v:
        return None
    return int(v, 2) if v else 0


def _sample_at_or_before(changes, t):
    """Last recorded value at or before time t (changes must be time-sorted)."""
    result = None
    for ct, cv in changes:
        if ct <= t:
            result = cv
        else:
            break
    return result


def _as_int(mask_or_int):
    return int(mask_or_int, 0) if isinstance(mask_or_int, str) else mask_or_int


def _normalize_bits(value, width):
    """Return a `width`-character 0/1/x/z string for a sampled signal value.

    None (no earlier recorded value at all -- including a role whose
    hier_path never appears in the VCD) is treated the same as reading pure
    X: an undriven net reads X in real 4-state simulation, so this is the
    accurate behavior, not a fallback for missing data.
    """
    if value is None:
        return "x" * width
    v = value.lower()
    if len(v) < width:
        v = "0" * (width - len(v)) + v  # VCD's own leading-bit-omission convention
    return v


def _is_defined(bits):
    return all(c in "01" for c in bits)


def _bits_to_int(bits):
    return int(bits, 2)


def _apply_transform(bits, transform):
    """bits is a width-character 0/1/x/z string (see _normalize_bits).
    Returns a plain int when the relevant bits are fully defined, or a bit
    string (still possibly containing x/z) otherwise -- emit.py's hex
    renderer accepts both, collapsing an x/z-containing hex digit to a
    single 'x'/'z' the way a real $fscanf %h read of the same value would."""
    if transform is None:
        return _bits_to_int(bits) if _is_defined(bits) else bits

    kind = transform["type"]
    width = len(bits)

    if kind == "mask":
        mask_int = _as_int(transform["mask"])
        # 4-state AND: a mask-0 bit is always 0 regardless of the source bit
        # (even X); a mask-1 bit passes the source bit through unchanged,
        # X/Z included -- exactly Verilog's own bitwise-AND semantics.
        masked = "".join(
            bits[j] if (mask_int >> (width - 1 - j)) & 1 else "0"
            for j in range(width)
        )
        return _bits_to_int(masked) if _is_defined(masked) else masked

    if kind == "subtract":
        if not _is_defined(bits):
            return bits
        return _bits_to_int(bits) - _as_int(transform["value"])

    if kind == "lookup":
        if not _is_defined(bits):
            return "x"  # an unknown selector makes the looked-up result unknown too
        key = str(_bits_to_int(bits))
        if key in transform["table"]:
            return transform["table"][key]
        if "default" in transform:
            return transform["default"]
        raise ValueError(f"lookup transform: value {key} not in table and no default given")

    if kind == "lanes":
        count, lane_width = transform["count"], transform["width"]
        # lane[0] is the most-significant slice (leftmost characters),
        # matching hardware bus-layout convention (e.g. {W[127:96], Z[95:64], Y[63:32], X[31:0]}).
        lanes = [bits[i * lane_width:(i + 1) * lane_width] for i in range(count)]
        return [_bits_to_int(lane) if _is_defined(lane) else lane for lane in lanes]

    raise ValueError(f"unknown transform type: {kind!r}")


def _field_value(sample, field, t):
    role = field["source"]
    bits = _normalize_bits(sample(role, t), sample.widths[role])
    return _apply_transform(bits, field.get("transform"))


class _Sampler:
    """Callable sample(role, t) backed by pre-filtered change history.

    Deliberately decoupled from where changes_by_path came from: either
    backend (fsdb2vcd+parse_vcd, or npi_reader's direct FSDB read) produces
    the exact same {hier_path: [(time, value_str), ...]} shape, so nothing
    below this point in the pipeline needs to know or care which one ran.
    """

    def __init__(self, config, changes_by_path):
        role_to_path = {s["role"]: s["hier_path"] for s in config["signals"]}
        role_to_path["__clock__"] = config["clock"]
        self.widths = {s["role"]: s["width"] for s in config["signals"]}
        self.changes = {
            role: changes_by_path.get(path, []) for role, path in role_to_path.items()
        }

    def __call__(self, role, t):
        return _sample_at_or_before(self.changes[role], t)

    def clock_edges(self, edge="rising"):
        want = "1" if edge == "rising" else "0"
        return [t for t, v in self.changes["__clock__"] if v == want]


def _qualifying_cycles(sample, clock_edges, roles, filters):
    """Clock edges at which ALL roles are simultaneously '1' and all filters
    pass -- one entry per qualifying cycle, so a multi-cycle burst yields one
    transaction per cycle rather than collapsing to a single edge."""

    def passes(t):
        return all(
            _bin_to_int(sample(flt["role"], t)) in flt["in"] for flt in filters
        )

    return [
        t
        for t in clock_edges
        if all(sample(r, t) == "1" for r in roles) and passes(t)
    ]


def _extract_single_phase(sample, clock_edges, protocol):
    qualifier = protocol["qualifier"]
    cycles = _qualifying_cycles(sample, clock_edges, qualifier["signals"], qualifier.get("filters", []))
    transactions = []
    for t in cycles:
        fields = {f["name"]: _field_value(sample, f, t) for f in protocol["fields"]}
        transactions.append({"time": t, "fields": fields})
    return transactions


def _extract_two_phase(sample, clock_edges, protocol):
    qualifier = protocol["qualifier"]
    req_q, resp_q = qualifier["request"], qualifier["response"]
    req_fields = [f for f in protocol["fields"] if f.get("phase", "request") == "request"]
    resp_fields = [f for f in protocol["fields"] if f.get("phase", "request") == "response"]

    # Pipeline/queue depth is counted from EVERY req&gnt / rvalid edge,
    # regardless of filters: a filtered-out request (e.g. a write, when only
    # reads are wanted) still occupies one FIFO slot and gets exactly one
    # response on real hardware. Filtering before pairing -- rather than
    # after -- was a real bug found while validating this against CV32E40P's
    # data bus: dropping write requests pre-pairing desynchronized the queue,
    # silently pairing each later read's address with the WRONG read's data.
    req_cycles = _qualifying_cycles(sample, clock_edges, req_q["signals"], [])
    resp_cycles = _qualifying_cycles(sample, clock_edges, resp_q["signals"], [])

    queue = collections.deque()
    for t in req_cycles:
        queue.append((t, {f["name"]: _field_value(sample, f, t) for f in req_fields}))

    req_filters = req_q.get("filters", [])
    resp_filters = resp_q.get("filters", [])

    def passes(filters, t):
        return all(_bin_to_int(sample(flt["role"], t)) in flt["in"] for flt in filters)

    transactions = []
    for t in resp_cycles:
        if not queue:
            break  # response with no matching queued request (e.g. reset-time noise)
        req_time, req_data = queue.popleft()
        if not (passes(req_filters, req_time) and passes(resp_filters, t)):
            continue
        fields = dict(req_data)
        fields.update({f["name"]: _field_value(sample, f, t) for f in resp_fields})
        transactions.append({"time": t, "request_time": req_time, "fields": fields})
    return transactions


def extract_transactions(source_path, config, protocol, approach="fsdb2vcd", bt=None, et=None):
    """Return a list of {"time": int, "fields": {name: value}} dicts, where a
    field's value is an int, OR (if that field read X/Z in the capture) a
    0/1/x/z bit string emit.py's hex renderer knows how to collapse, OR a
    list of either if its Layer 2 "lanes" transform was used (see Layer 3's
    per-field "lane: true" to consume it).

    "time" is in whatever unit the source declares (Verdi's fsdb2vcd
    typically emits picoseconds, and npi_reader reports the FSDB's own
    native time unit, which is usually also picoseconds) -- the engine
    treats it as an opaque ordering/timestamp value and never converts
    units itself.

    `approach` selects where changes_by_path comes from:
      - "fsdb2vcd" (default): `source_path` is an already-converted VCD
        (see fsdb_to_vcd), read via vcd_parse.parse_vcd.
      - "fsdbnpi": `source_path` is the FSDB itself, read directly via
        Verdi's NPI Python binding (npi_reader.py) -- no VCD involved.
        `bt`/`et` (plain integers in the FSDB's native time unit, NOT
        fsdb2vcd's unit-suffixed strings) restrict to a time window the
        same way fsdb_to_vcd's -bt/-et do for the other approach.
    Both produce the identical {hier_path: [(time, value_str), ...]} shape
    internally, so everything below _Sampler is approach-agnostic.
    """
    role_to_path = {s["role"]: s["hier_path"] for s in config["signals"]}
    role_to_path["__clock__"] = config["clock"]
    wanted_paths = list(role_to_path.values())

    if approach == "fsdb2vcd":
        changes_by_path = parse_vcd(source_path, wanted_paths)
    elif approach == "fsdbnpi":
        from . import npi_reader
        changes_by_path = npi_reader.read_changes(source_path, wanted_paths, bt=bt, et=et)
    else:
        raise ValueError(f"unknown approach: {approach!r}")

    sample = _Sampler(config, changes_by_path)
    clock_edges = sample.clock_edges(config.get("clock_edge", "rising"))
    qualifier = protocol["qualifier"]
    if "signals" in qualifier:
        return _extract_single_phase(sample, clock_edges, protocol)
    return _extract_two_phase(sample, clock_edges, protocol)
