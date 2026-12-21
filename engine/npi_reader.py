"""Direct FSDB signal-activity reading via Verdi's NPI (Native Programming
Interface) Python binding (pynpi.wave) -- the "fsdbnpi" --approach
alternative to fsdb2vcd+VCD parsing (vcd_parse.py).

Why this exists: fsdb2vcd converts the ENTIRE requested scope into a VCD
file before this engine reads it back -- fine for a module-level capture,
but on a chip-level FSDB its cost scales with total signal
count in that scope, not with what config.yaml actually declared (this is
what config.yaml's `fsdb_scope` works around). NPI instead looks up and
reads back exactly the signals `_Sampler` asks for, one at a time, straight
out of the FSDB -- no intermediate file, and no scope-restriction workaround
needed, since only the wanted signals are ever touched.

Trade-off: this requires Verdi's `pynpi` package (supplied with the
vendor installation) on PYTHONPATH and its shared libraries
on LD_LIBRARY_PATH, checks out an NPI/Verdi license, and touches the FSDB
once per signal rather than once for the whole scope -- so its speed relative
to fsdb2vcd depends on the access pattern (many signals in a subtree, or few
signals in a large design). Neither
approach is strictly better; --approach lets you pick per run.

Returns the exact same {hier_path: [(time, value_str), ...]} shape
vcd_parse.parse_vcd does, so _Sampler in extract.py can use either
backend interchangeably without caring which one produced its data.
"""
import sys

_wave = None


def _lib():
    """Import and initialize pynpi.wave exactly once per process (repeated
    wave.init() calls are not known to be safe; repeated open()/close() on
    the library IS safe -- verified empirically)."""
    global _wave
    if _wave is None:
        try:
            import pynpi.wave as wave
        except ImportError as e:
            raise RuntimeError(
                "fsdbnpi approach requires Verdi's pynpi package on PYTHONPATH "
                "(vendor-supplied binding) and its libs on "
                "LD_LIBRARY_PATH (vendor-supplied libraries) "
                "-- see README.md"
            ) from e
        wave.init(sys.executable)
        _wave = wave
    return _wave


def _sig_by_path(wave, fsdb, path):
    if "." in path:
        parent_path = path.rsplit(".", 1)[0]
        parent = wave.sig_by_name(fsdb, parent_path, None)
        if parent:
            iterator = wave.iter_member(parent)
            member = wave.iter_sig_next(iterator)
            while member:
                if wave.sig_property_str(wave.SigFullName, member) == path:
                    return member, iterator
                member = wave.iter_sig_next(iterator)
            wave.iter_sig_stop(iterator)

    return wave.sig_by_name(fsdb, path, None), None


def read_changes(fsdb_path, wanted_paths, bt=None, et=None):
    """Return {hier_path: [(time, value_str), ...]} for each path in
    wanted_paths, read directly from the FSDB.

    `wanted_paths` use config.yaml's own dot-separated hier_path form --
    NPI's sig_by_name takes that hierarchy directly, unlike fsdb2vcd's -s
    scoping which needs slash-separated paths.

    `bt`/`et`, if given, are plain integers in the FSDB's own native time
    unit (e.g. picoseconds -- whatever `wave.min_time`/`max_time` report),
    NOT fsdb2vcd's unit-suffixed strings ("500ns") -- NPI's own time API
    only deals in that raw integer form. `bt` seeks directly via the
    library's own goto_time (an O(log n) jump, not a linear scan from the
    start) rather than reading and discarding everything before it.

    goto_time(vct, bt) lands on the last change AT OR BEFORE bt, not the
    first change AT OR AFTER it -- that carried-over value is the value
    actually in effect once the window starts, so it is kept (with its
    reported time clamped up to bt) rather than dropped. Dropping it would
    make anything sampled between bt and the first real change inside the
    window wrongly read as undefined, the same "starting state" problem
    that arises for any windowed read.
    """
    wave = _lib()
    f = wave.open(str(fsdb_path))
    if not f:
        raise RuntimeError(f"pynpi failed to open FSDB: {fsdb_path}")
    try:
        changes = {}
        for path in wanted_paths:
            sig, member_iterator = _sig_by_path(wave, f, path)
            if not sig:
                changes[path] = []
                continue
            vct = wave.create_vct(sig)
            try:
                values = []
                ok = wave.goto_time(vct, bt) if bt is not None else wave.goto_first(vct)
                first = True
                while ok:
                    t = wave.vct_time(vct)[1]
                    if et is not None and t > et:
                        break
                    if bt is not None and first:
                        t = max(t, bt)
                    values.append((t, wave.get_value_str(vct, wave.BinStrVal, 0, 0)))
                    first = False
                    ok = wave.goto_next(vct)
                changes[path] = values
            finally:
                wave.release_vct(vct)
                if member_iterator:
                    wave.iter_sig_stop(member_iterator)
        return changes
    finally:
        wave.close(f)
