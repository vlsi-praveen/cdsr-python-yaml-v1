"""Minimal streaming VCD parser.

Only extracts value-change history for an explicit set of wanted hierarchical
paths (dot-separated, e.g. "tb.tl_if.h2d.a_valid") -- everything else is
skipped without being held in memory. This is deliberately small: the engine
gets its waveform data by converting a captured FSDB to VCD with Verdi's
`fsdb2vcd` and then filtering here, rather than depending on any FSDB-specific
binary format.
"""


def parse_vcd(vcd_path, wanted_paths):
    """Return {hier_path: [(time, value_str), ...]} for each path in wanted_paths.

    value_str is the raw VCD value token (e.g. "1", "0", "1010", "x...").
    Only paths present in wanted_paths are tracked; paths not found in the
    VCD simply map to an empty list.
    """
    wanted = set(wanted_paths)
    id_to_path = {}
    scope_stack = []
    changes = {p: [] for p in wanted}
    cur_time = 0
    in_defs = True

    with open(vcd_path, "r", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue

            if in_defs:
                if line.startswith("$scope"):
                    parts = line.split()
                    scope_stack.append(parts[2])
                elif line.startswith("$upscope"):
                    scope_stack.pop()
                elif line.startswith("$var"):
                    parts = line.split()
                    vid = parts[3]
                    vname = parts[4]
                    full_path = ".".join(scope_stack + [vname])
                    if full_path in wanted:
                        id_to_path[vid] = full_path
                elif line.startswith("$enddefinitions"):
                    in_defs = False
                continue

            if line.startswith("#"):
                cur_time = int(line[1:])
            elif line[0] in "bBrRsS":
                # vector/real/string value: "<marker><value> <id>"
                try:
                    value, vid = line[1:].split(None, 1)
                except ValueError:
                    continue
                path = id_to_path.get(vid.strip())
                if path is not None:
                    changes[path].append((cur_time, value))
            elif line[0] in "01xXzZ":
                # scalar value: "<value><id>" (no space)
                value, vid = line[0], line[1:]
                path = id_to_path.get(vid)
                if path is not None:
                    changes[path].append((cur_time, value))

    return changes
