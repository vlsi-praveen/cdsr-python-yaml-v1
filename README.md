# CDSR: Configuration-Driven Stimulus Reconstruction (release v1.1)

Artifact for the manuscript *A Reusable Three-Layer Configuration Framework for
FSDB-to-Module-Level Stimulus Replay*. A single Python engine turns a captured
FSDB plus three YAML files (Layer 1 signal probing, Layer 2 protocol semantics,
Layer 3 replay-target mapping) into module-level stimulus. Apache-2.0.

## Requirements

* Python 3.9+, `pip install -r requirements.txt` (PyYAML, jsonschema, Jinja2).
* **Licensed Synopsys tools are required to read FSDB**: `fsdb2vcd` (Verdi) for the
  default backend, or Verdi's NPI Python binding for `--approach fsdbnpi`. The engine
  cannot read FSDB without them. Unit tests need no simulator or waveform.
* To regenerate the waveforms: a licensed simulator and waveform toolchain, plus the public OpenTitan and
  core-v-verif sources at the revisions in `MANIFEST.json`, with the patches in
  `testbench_patches/`.
* NPI backend only: put the vendor's `pynpi` package on `PYTHONPATH` and its shared libraries on
  `LD_LIBRARY_PATH`; an NPI licence is also needed. The default `fsdb2vcd` backend needs only the
  `fsdb2vcd` utility on `PATH`.

## Run

    python -m engine.cli --fsdb waves.fsdb \
        --config subsystems/otbn/config.yaml --protocol subsystems/otbn/protocol.yaml \
        --dest-tb subsystems/otbn/dest_tb.yaml --out replay.hex --metrics metrics.json

Which files pair with which (a config and protocol must declare the same roles):

| Experiment | Layer 1 | Layer 2 | Layer 3 |
|---|---|---|---|
| AES `aes_smoke` extraction (207 tx) | `aes/config.yaml` | `aes_smoke/protocol.yaml` | `aes_smoke/dest_tb.yaml` |
| AES chip-to-IP replay (50 ops/seed) | `aes/chip_source.yaml` | `aes/protocol.yaml` | `aes/dest_tb.yaml` (or `dest_tb_captured_response.yaml`) |
| OTBN | `otbn/config.yaml` | `otbn/protocol.yaml` | `otbn/dest_tb.yaml` |
| CV32E40P (repeat `--config/--protocol` pairs) | `cv32e40p/config.yaml`, `config_data.yaml` | `protocol.yaml`, `protocol_data.yaml` | `cv32e40p/dest_tb.yaml` (or `dest_tb_word_addressed.yaml`) |

`aes/config.yaml` alone does **not** pair with `aes/protocol.yaml`: the latter reads
response roles that only `aes/chip_source.yaml` declares.

Unit tests: `python -m unittest discover -s tests -v` (31 tests; run from the repository root).
Golden comparison: `python scripts/cv32e40p_golden_check.py <repository root> <waves.fsdb> <golden hello-world.hex> <replay byte image> <out.json>`.

## Evidence behind the paper's numbers

| Paper item | File |
|---|---|
| Table 5 and Section 3.2.3 (CV32E40P golden comparison) | `evidence/cv32e40p_golden_check.json`; script `scripts/cv32e40p_golden_check.py` |
| Table 8 (same transactions, two Layer 3 files) | `evidence/portability/` |
| Section 2.3 (engine re-run on the three benchmarks) | `evidence/aes_smoke_replay_seq.sv`, and the OTBN, CV32E40P and Chip AES outputs in `evidence/runs/` (one generated output per workload); SHA-256 values in `evidence/OUTPUT_SHA256.txt` (the earlier reference outputs are not included) |
| Ten-run AES experiment, one stimulus (Sections 3.2.1, 3.3) | `evidence/seeds/seed_*/` (replay sequence, SHA-256, FSDB size), `evidence/seeds/CROSS_UVM_RESULTS.csv` |
| Injected defect and testbench modifications | `testbench_patches/` |

## Counting rule for configuration cost (Table 3)

Physical lines (`wc -l`) of the files above, comments and descriptions included; the
Jinja2 template is counted for sequence targets.

## Columns of `evidence/seeds/CROSS_UVM_RESULTS.csv`

Each stage column is `PASS` when the expected outcome was observed; for `bug_source`, `bug_destination` and
`fixed_*`, `PASS` means the BUGREV failure was reproduced (source chip test fails; destination scoreboard reports the
mismatch) and the FIXREV run passes. `transaction_mismatches` is 0 for all ten seeds (the transaction-level alignment check passed for each);
the underlying alignment trace is summarized in the paper and not redistributed.

## Not included

Raw `.fsdb`/`.vcd` waveforms and complete simulator logs (size and licensed-tool
output). Waveform sizes and SHA-256 hashes of the replay sequences are provided instead.
Runtime and memory measurements are not part of this release.
The script in `scripts/` covers the CV32E40P golden comparison;
its capture path is a command-line argument, and the golden
`hello-world.hex` must be built from core-v-verif. The ten-seed simulation runs and the Table 8 renders
are not wrapped in scripts: the commands are the standard OpenTitan/core-v-verif simulation flows plus
`python -m engine.cli` with the YAML files under `subsystems/` and `evidence/portability/`.
`testbench_patches/` contains the changes that affect the reported experiment.

## Third-party material and trademarks

See `NOTICE`. The patches in `testbench_patches/` are diffs against OpenTitan (Apache-2.0) and core-v-verif
(Solderpad Hardware License); those licences continue to apply to the patched hunks, and the upstream sources
are not bundled. Synopsys, Verdi and FSDB are trademarks of their owners; no vendor software or libraries
are included.

## File names

The per-seed replay sequence `evidence/seeds/seed_*/aes_input_only_replay_vseq.sv` is the `aes_fsdb_replay_vseq` sequence of the paper (input-only replay); `evidence/aes_smoke_replay_seq.sv` is the `aes_fsdb_replay_seq` sequence of the `aes_smoke` extraction benchmark. `subsystems/_template/dest_tb.yaml` is a placeholder stub and is not expected to validate.
Patches under `testbench_patches/` remain under the licence of the upstream project they modify, not under this repository's licence.
The files `cdsr-reviewer-artifact-v1.0.*` in the repository root are the earlier minimal release (engine and configurations only).
