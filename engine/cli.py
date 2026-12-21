"""Command-line entry point: FSDB + 3-layer YAML -> module-level stimulus.

    python -m engine.cli \\
        --fsdb waves.fsdb \\
        --config subsystems/aes/config.yaml \\
        --protocol subsystems/aes/protocol.yaml \\
        --dest-tb subsystems/aes/dest_tb.yaml \\
        --out results/aes/replay_seq.sv

--config/--protocol may each be repeated (in matching order) to assemble one
destination image from multiple bus vantage points into the same FSDB --
e.g. CV32E40P's instruction-fetch AND data-load OBI ports both feed the
same unified memory image, since a single hex file backs both on that TB.

--bt/--et restrict extraction to a slice of simulation time instead of the
whole capture, useful when you only care about one phase of a long run and
don't want to pay to convert/scan all of it. Their syntax depends on
--approach: fsdb2vcd (default) takes fsdb2vcd's own unit-suffixed strings
("500ns"); fsdbnpi takes plain integers in the FSDB's native time unit
(e.g. "500000" for 500ns on a picosecond-scale FSDB) since NPI's own time
API has no unit-suffix parsing.

--approach selects the extraction backend:
  - fsdb2vcd (default): convert the FSDB to VCD first (fsdb2vcd), then
    parse that VCD. Battle-tested, but a chip-level FSDB can need
    config.yaml's `fsdb_scope` to keep fsdb2vcd's memory use bounded,
    since it converts everything in the requested scope up front.
  - fsdbnpi: read the FSDB directly via Verdi's NPI Python binding
    (engine/npi_reader.py), no intermediate VCD file -- only ever touches
    the specific signals config.yaml declares, so `fsdb_scope` is not
    needed (there is nothing to scope: it never sees the rest of the
    design at all). Requires pynpi on PYTHONPATH/LD_LIBRARY_PATH and
    checks out an NPI/Verdi license -- see README.md.
"""
import argparse
import pathlib
import sys
import tempfile
import time

from . import emit as emit_mod
from . import extract as extract_mod
from . import schema


def _parse_npi_time(value, flag_name):
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        raise SystemExit(
            f"{flag_name}={value!r}: --approach fsdbnpi needs a plain integer in the "
            f"FSDB's native time unit (no ns/us/ps suffix) -- fsdb2vcd's unit-suffixed "
            f"syntax ({flag_name} 500ns) only applies to --approach fsdb2vcd"
        )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fsdb", required=True, type=pathlib.Path)
    p.add_argument("--config", required=True, action="append", type=pathlib.Path)
    p.add_argument("--protocol", required=True, action="append", type=pathlib.Path)
    p.add_argument("--dest-tb", required=True, type=pathlib.Path)
    p.add_argument("--out", required=True, type=pathlib.Path)
    p.add_argument("--approach", choices=["fsdb2vcd", "fsdbnpi"], default="fsdb2vcd",
                    help="Extraction backend (default: fsdb2vcd). See module docstring.")
    p.add_argument("--keep-vcd", type=pathlib.Path, default=None,
                    help="Also save the intermediate VCD here (debugging; --approach fsdb2vcd only).")
    p.add_argument("--metrics", type=pathlib.Path, default=None,
                    help="Write a small JSON metrics record here.")
    p.add_argument("--bt", default=None,
                    help="Only extract from this simulation time onward (syntax depends on --approach).")
    p.add_argument("--et", default=None,
                    help="Only extract up to this simulation time (syntax depends on --approach).")
    args = p.parse_args(argv)

    if len(args.config) != len(args.protocol):
        p.error("--config and --protocol must be given the same number of times")
    if args.approach == "fsdbnpi" and args.keep_vcd:
        print("[warning] --keep-vcd has no effect with --approach fsdbnpi "
              "(no intermediate VCD is ever created)", file=sys.stderr)

    sources = []
    for config_path, protocol_path in zip(args.config, args.protocol):
        config = schema.load_config(config_path)
        protocol = schema.load_protocol(protocol_path)
        schema.check_consistency(config, protocol)
        sources.append((config, protocol))
    dest_tb = schema.load_dest_tb(args.dest_tb)

    t0 = time.time()
    if args.approach == "fsdb2vcd":
        # Scope the fsdb2vcd conversion down to what Layer 1 actually
        # declared, IF every source declares a scope -- if even one
        # doesn't, fall back to a full (unscoped) conversion rather than
        # silently missing that source's signals.
        scopes = [c.get("fsdb_scope") for c, _ in sources]
        scopes = scopes if all(scopes) else None

        with tempfile.TemporaryDirectory() as tmp:
            vcd_path = pathlib.Path(args.keep_vcd) if args.keep_vcd else pathlib.Path(tmp) / "capture.vcd"
            extract_mod.fsdb_to_vcd(args.fsdb, vcd_path, scopes=scopes, bt=args.bt, et=args.et)
            t_convert = time.time()

            transactions = []
            for config, protocol in sources:
                transactions += extract_mod.extract_transactions(
                    vcd_path, config, protocol, approach="fsdb2vcd")
            t_extract = time.time()
    else:
        npi_bt = _parse_npi_time(args.bt, "--bt")
        npi_et = _parse_npi_time(args.et, "--et")
        t_convert = time.time()  # no separate conversion step for this approach

        transactions = []
        for config, protocol in sources:
            transactions += extract_mod.extract_transactions(
                args.fsdb, config, protocol, approach="fsdbnpi", bt=npi_bt, et=npi_et)
        t_extract = time.time()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    n_written = emit_mod.emit(transactions, dest_tb, args.out)
    t_emit = time.time()

    subsystem = sources[0][0]["subsystem"]
    print(f"[{subsystem}] {len(transactions)} transaction(s) extracted from "
          f"{len(sources)} source(s) via {args.approach}, {n_written} written to {args.out} "
          f"(variety={dest_tb['variety']})",
          file=sys.stderr)

    if args.metrics:
        import json
        metrics = {
            "subsystem": subsystem,
            "variety": dest_tb["variety"],
            "approach": args.approach,
            "n_sources": len(sources),
            "bt": args.bt,
            "et": args.et,
            "fsdb_bytes": args.fsdb.stat().st_size,
            "n_transactions": len(transactions),
            "n_written": n_written,
            "fsdb_to_vcd_seconds": t_convert - t0,
            "extract_seconds": t_extract - t_convert,
            "emit_seconds": t_emit - t_extract,
            "total_seconds": t_emit - t0,
        }
        args.metrics.parent.mkdir(parents=True, exist_ok=True)
        args.metrics.write_text(json.dumps(metrics, indent=2))

    return 0


if __name__ == "__main__":
    sys.exit(main())
