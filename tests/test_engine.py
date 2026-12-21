"""Unit tests for the fsdb_replay engine, isolated from any real simulator.

Uses a small hand-written synthetic VCD (rather than a captured FSDB/full
chip regression) so Layer 1/2/3 parsing logic can be validated in seconds.
End-to-end runs against captured FSDBs (OpenTitan AES, hw/ip/aes/dv)
are reported in the paper and need the licensed FSDB tools.
"""
import pathlib
import sys
import tempfile
import types
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from engine import emit, extract, npi_reader, schema  # noqa: E402

# Timeline (clock rising edges at 10,20,30,40,50): valid&ready both high at
# t=10 (txn, data=0x11), ready drops at t=20, valid re-asserts at t=30 but
# ready is still low (no txn), ready re-asserts at t=40 giving a second
# qualifying cycle (txn, data=0xff), then both drop at t=50.
SYNTHETIC_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! valid $end
$var wire 1 @ ready $end
$var wire 8 # data $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
0@
b00000000 #
$end
#10
1&
1!
1@
b00010001 #
#15
0&
#20
1&
0!
0@
#25
0&
#30
1&
1!
b11111111 #
#35
0&
#40
1&
1@
#45
0&
#50
1&
0!
0@
"""

PROBE = {
    "subsystem": "synthetic",
    "clock": "tb.clk",
    "signals": [
        {"role": "req_valid", "hier_path": "tb.valid", "width": 1},
        {"role": "req_ready", "hier_path": "tb.ready", "width": 1},
        {"role": "data", "hier_path": "tb.data", "width": 8},
    ],
}

PROTOCOL = {
    "subsystem": "synthetic",
    "protocol": "test_handshake",
    "qualifier": {"signals": ["req_valid", "req_ready"]},
    "fields": [{"name": "data", "source": "data"}],
}


class EngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "synthetic.vcd"
        self.vcd_path.write_text(SYNTHETIC_VCD)

    def test_extract_transactions_at_each_qualifying_clock_cycle(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE, PROTOCOL)
        self.assertEqual([t["fields"]["data"] for t in txns], [0x11, 0xFF])
        self.assertEqual([t["time"] for t in txns], [10, 40])

    def test_emit_file_variety(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE, PROTOCOL)
        dest_tb = {
            "subsystem": "synthetic",
            "variety": "file",
            "target": {"format": "hex8", "field": "data"},
        }
        out_path = pathlib.Path(self._tmp.name) / "out.hex"
        n = emit.emit(txns, dest_tb, out_path)
        self.assertEqual(n, 2)
        self.assertEqual(out_path.read_text().splitlines(), ["11", "ff"])

    def test_emit_file_addressed_variety_handles_nonmonotonic_capture_order(self):
        # Simulates a branchy fetch trace: address 0x8 fetched, then a jump to
        # 0x4, then back to 0xc -- capture order is not address order, and
        # 0x8 is refetched later with the SAME data (a loop) so it must be
        # deduplicated, not duplicated, in the reconstructed image.
        txns = [
            {"time": 10, "fields": {"address": 0x8, "data": 0xAAAA}},
            {"time": 20, "fields": {"address": 0x4, "data": 0xBBBB}},
            {"time": 30, "fields": {"address": 0xC, "data": 0xCCCC}},
            {"time": 40, "fields": {"address": 0x8, "data": 0xAAAA}},
        ]
        dest_tb = {
            "subsystem": "synthetic",
            "variety": "file",
            "target": {
                "format": "hex32_addressed",
                "address_field": "address",
                "data_field": "data",
                "word_size_bytes": 4,
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "out_addressed.hex"
        n = emit.emit(txns, dest_tb, out_path)
        self.assertEqual(n, 3)  # 3 unique word addresses, not 4 captures
        # Word indices 1(0x4), 2(0x8), 3(0xc) are contiguous, so only a single
        # leading "@1" is needed -- no per-line marker.
        self.assertEqual(
            out_path.read_text().splitlines(),
            ["@1", "0000bbbb", "0000aaaa", "0000cccc"],
        )

    def test_emit_file_bytes_addressed_variety(self):
        txns = [{"time": 10, "fields": {"address": 0x8, "data": 0xDEADBEEF}}]
        dest_tb = {
            "subsystem": "synthetic",
            "variety": "file",
            "target": {
                "format": "hex_bytes_addressed",
                "address_field": "address",
                "data_field": "data",
                "data_width_bytes": 4,
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "out_bytes.hex"
        n = emit.emit(txns, dest_tb, out_path)
        self.assertEqual(n, 4)
        # little-endian: 0xEF, 0xBE, 0xAD, 0xDE at bytes 8,9,10,11
        self.assertEqual(
            out_path.read_text().splitlines(),
            ["@8", "ef", "be", "ad", "de"],
        )

    def test_emit_sequence_variety(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE, PROTOCOL)
        dest_tb = {
            "subsystem": "synthetic",
            "variety": "sequence",
            "target": {
                "template": "uvm_sequence.sv.j2",
                "sequence_class": "synthetic_replay_seq",
                "item_class": "synthetic_seq_item",
                "field_map": {"data": "payload"},
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "out.sv"
        n = emit.emit(txns, dest_tb, out_path)
        self.assertEqual(n, 2)
        body = out_path.read_text()
        self.assertIn("class synthetic_replay_seq extends uvm_sequence", body)
        self.assertIn("req.payload = 'h11;", body)
        self.assertIn("req.payload = 'hff;", body)

    def test_emit_opentitan_sequence_preserves_semantic_response_checks(self):
        txns = [
            {"time": 10, "fields": {
                "opcode": 4, "address": 0x84, "data": 0,
                "mask": 0xF, "response_data": 0x11, "response_error": 0,
            }},
            {"time": 20, "fields": {
                "opcode": 4, "address": 0x64, "data": 0,
                "mask": 0xF, "response_data": 0xDEADBEEF, "response_error": 0,
            }},
            {"time": 30, "fields": {
                "opcode": 0, "address": 0x40, "data": 0x12345678,
                "mask": 0xF, "response_data": 0, "response_error": 1,
            }},
        ]
        dest_tb = {
            "subsystem": "aes",
            "variety": "sequence",
            "target": {
                "template": "opentitan_tl_vseq.sv.j2",
                "sequence_class": "aes_replay_vseq",
                "base_class": "aes_base_vseq",
                "opcode_field": "opcode",
                "address_field": "address",
                "data_field": "data",
                "mask_field": "mask",
                "response_data_field": "response_data",
                "response_error_field": "response_error",
                "checked_read_addresses": [0x64, 0x68, 0x6C, 0x70],
                "status_poll_address": 0x84,
                "message_end_read_address": 0x70,
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "aes_replay.sv"
        emit.emit(txns, dest_tb, out_path)
        body = out_path.read_text()
        self.assertIn("csr_spinwait(.ptr(ral.status),", body)
        self.assertIn(".exp_data(32'h00000011)", body)
        self.assertIn(".addr(32'h00000064)", body)
        self.assertIn(".exp_data(32'hdeadbeef)", body)
        self.assertEqual(body.count(".check_exp_data(1'b1)"), 1)
        self.assertIn(".addr(32'h00000040)", body)
        self.assertIn(".exp_err_rsp(1'b1)", body)
        self.assertIn("cfg.num_messages = 0;", body)

        txns.append({"time": 40, "fields": {
            "opcode": 4, "address": 0x70, "data": 0,
            "mask": 0xF, "response_data": 0, "response_error": 0,
        }})
        emit.emit(txns, dest_tb, out_path)
        self.assertIn("cfg.num_messages = 1;", out_path.read_text())

        dest_tb["target"]["checked_read_addresses"] = []
        emit.emit(txns, dest_tb, out_path)
        reference_body = out_path.read_text()
        self.assertIn(".addr(32'h00000064)", reference_body)
        self.assertNotIn(".check_exp_data(1'b1)", reference_body)
        self.assertNotIn(".exp_data(32'hdeadbeef)", reference_body)

    def test_schema_consistency_catches_unknown_role(self):
        bad_protocol = dict(PROTOCOL, qualifier={"signals": ["req_valid", "nonexistent_role"]})
        with self.assertRaises(ValueError):
            schema.check_consistency(PROBE, bad_protocol)


# Regression test for a real bug found while validating against CV32E40P's
# actual OBI waveform: its prefetch buffer holds req&gnt asserted across
# MANY consecutive cycles (back-to-back pipelined fetches) rather than
# pulsing for one cycle per transaction like AES/OTBN's TileLink driver
# does. Sampling only at qualifier-signal transition times collapsed an
# entire 3-cycle burst into a single captured transaction, silently
# dropping two real fetches. Correct behavior requires checking the
# qualifier at every clock cycle.
BURST_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! valid $end
$var wire 1 @ ready $end
$var wire 8 # data $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
0@
b00000000 #
$end
#10
1&
1!
1@
b10101010 #
#15
0&
#20
1&
b10111011 #
#25
0&
#30
1&
b11001100 #
#35
0&
#40
1&
0!
0@
#45
0&
"""

BURST_PROTOCOL = dict(PROTOCOL)


class BurstEngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "burst.vcd"
        self.vcd_path.write_text(BURST_VCD)

    def test_continuous_multi_cycle_assertion_yields_one_transaction_per_cycle(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE, BURST_PROTOCOL)
        self.assertEqual([t["fields"]["data"] for t in txns], [0xAA, 0xBB, 0xCC])
        self.assertEqual([t["time"] for t in txns], [10, 20, 30])


# Pipelined, split-phase (OBI-style) protocol: address handshake (req&gnt) now,
# data response (rvalid) later -- and a SECOND request is issued (t=20) before
# the FIRST response arrives (t=30), so naive same-time sampling would pair
# the wrong address with the wrong data. Correct behavior requires FIFO
# pairing across the two independent qualifying-edge streams.
TWO_PHASE_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! req $end
$var wire 1 @ gnt $end
$var wire 8 # addr $end
$var wire 1 % rvalid $end
$var wire 8 ^ rdata $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
0@
b00000000 #
0%
b00000000 ^
$end
#10
1&
1!
1@
b10101010 #
#15
0&
0!
0@
#20
1&
1!
1@
b10111011 #
#25
0&
0!
0@
#30
1&
1%
b00010001 ^
#35
0&
0%
#40
1&
1%
b00100010 ^
#45
0&
0%
"""

TWO_PHASE_PROBE = {
    "subsystem": "synthetic_obi",
    "clock": "tb.clk",
    "signals": [
        {"role": "req", "hier_path": "tb.req", "width": 1},
        {"role": "gnt", "hier_path": "tb.gnt", "width": 1},
        {"role": "addr", "hier_path": "tb.addr", "width": 8},
        {"role": "rvalid", "hier_path": "tb.rvalid", "width": 1},
        {"role": "rdata", "hier_path": "tb.rdata", "width": 8},
    ],
}

TWO_PHASE_PROTOCOL = {
    "subsystem": "synthetic_obi",
    "protocol": "obi_test",
    "qualifier": {
        "request": {"signals": ["req", "gnt"]},
        "response": {"signals": ["rvalid"]},
    },
    "fields": [
        {"name": "address", "source": "addr", "phase": "request"},
        {"name": "data", "source": "rdata", "phase": "response"},
    ],
}


class TwoPhaseEngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "two_phase.vcd"
        self.vcd_path.write_text(TWO_PHASE_VCD)

    def test_fifo_pairing_survives_pipelined_overlap(self):
        txns = extract.extract_transactions(self.vcd_path, TWO_PHASE_PROBE, TWO_PHASE_PROTOCOL)
        self.assertEqual(
            [(t["fields"]["address"], t["fields"]["data"]) for t in txns],
            [(0xAA, 0x11), (0xBB, 0x22)],
        )

    def test_schema_consistency_handles_two_phase_qualifier(self):
        # Should not raise: every referenced role (req, gnt, rvalid, addr, rdata)
        # is declared in the probe.
        schema.check_consistency(TWO_PHASE_PROBE, TWO_PHASE_PROTOCOL)


# Regression test for a real bug found while validating against CV32E40P's
# data bus: a filtered-out request (a write, when only reads are wanted)
# still occupies one FIFO slot and gets exactly one response on real
# hardware. Filtering BEFORE pairing desynchronized the queue, causing the
# read AFTER the write to pair with the write's response data instead of
# its own. request=(0xA,read), (0xB,write), (0xC,read); the write's
# response must be consumed and discarded without shifting the 0xC/0x33
# pairing.
FILTERED_TWO_PHASE_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! req $end
$var wire 1 @ gnt $end
$var wire 8 # addr $end
$var wire 1 ~ we $end
$var wire 1 % rvalid $end
$var wire 8 ^ rdata $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
1@
b00000000 #
0~
0%
b00000000 ^
$end
#10
1&
1!
b00001010 #
#15
0&
0!
#20
1&
1!
b00001011 #
1~
#25
0&
0!
0~
#30
1&
1!
b00001100 #
#35
0&
0!
#40
1&
1%
b00010001 ^
#45
0&
0%
#50
1&
1%
b00100010 ^
#55
0&
0%
#60
1&
1%
b00110011 ^
#65
0&
0%
"""

FILTERED_TWO_PHASE_PROBE = {
    "subsystem": "synthetic_obi_rw",
    "clock": "tb.clk",
    "signals": [
        {"role": "req", "hier_path": "tb.req", "width": 1},
        {"role": "gnt", "hier_path": "tb.gnt", "width": 1},
        {"role": "addr", "hier_path": "tb.addr", "width": 8},
        {"role": "we", "hier_path": "tb.we", "width": 1},
        {"role": "rvalid", "hier_path": "tb.rvalid", "width": 1},
        {"role": "rdata", "hier_path": "tb.rdata", "width": 8},
    ],
}

FILTERED_TWO_PHASE_PROTOCOL = {
    "subsystem": "synthetic_obi_rw",
    "protocol": "obi_test_rw",
    "qualifier": {
        "request": {"signals": ["req", "gnt"], "filters": [{"role": "we", "in": [0]}]},
        "response": {"signals": ["rvalid"]},
    },
    "fields": [
        {"name": "address", "source": "addr", "phase": "request"},
        {"name": "data", "source": "rdata", "phase": "response"},
    ],
}


class FilteredTwoPhaseEngineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "filtered_two_phase.vcd"
        self.vcd_path.write_text(FILTERED_TWO_PHASE_VCD)

    def test_filtered_request_still_consumes_its_response_slot(self):
        txns = extract.extract_transactions(self.vcd_path, FILTERED_TWO_PHASE_PROBE, FILTERED_TWO_PHASE_PROTOCOL)
        self.assertEqual(
            [(t["fields"]["address"], t["fields"]["data"]) for t in txns],
            [(0x0A, 0x11), (0x0C, 0x33)],
        )


# Regression/coverage for capabilities added to support a real subsystem
# (wide-record style: falling-edge sampling, lookup/mask/lane-split transforms,
# and multi-record fan-out on emit) that no prior subsystem needed.
# Falling clock edges at t=15 and t=25 (both qualifying: cmd_valid=1); a
# third falling edge at t=35 does not qualify (cmd_valid deasserted by then).
TRANSFORMS_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! cmd_valid $end
$var wire 3 @ op_type $end
$var wire 8 # gpr $end
$var wire 16 % bus $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
b000 @
b00000000 #
b0000000000000000 %
$end
#10
1&
#15
0&
1!
b010 @
b11111111 #
b1010101011001100 %
#20
1&
#25
0&
#30
1&
0!
#35
0&
"""

PROBE_FALLING_EDGE = {
    "subsystem": "multirecord_test",
    "clock": "tb.clk",
    "clock_edge": "falling",
    "signals": [
        {"role": "cmd_valid", "hier_path": "tb.cmd_valid", "width": 1},
        {"role": "op_type", "hier_path": "tb.op_type", "width": 3},
        {"role": "gpr", "hier_path": "tb.gpr", "width": 8},
        {"role": "bus", "hier_path": "tb.bus", "width": 16},
    ],
}

PROTOCOL_WITH_TRANSFORMS = {
    "subsystem": "multirecord_test",
    "protocol": "test_transforms",
    "qualifier": {"signals": ["cmd_valid"]},
    "fields": [
        {"name": "b_mode", "source": "op_type", "transform": {"type": "lookup", "table": {"0": 0, "1": 1, "2": 99}}},
        {"name": "gpr_masked", "source": "gpr", "transform": {"type": "mask", "mask": "0x0F"}},
        {"name": "lanes", "source": "bus", "transform": {"type": "lanes", "count": 2, "width": 8}},
    ],
}


class TransformsAndFallingEdgeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "transforms.vcd"
        self.vcd_path.write_text(TRANSFORMS_VCD)

    def test_falling_edge_sampling_and_field_transforms(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE_FALLING_EDGE, PROTOCOL_WITH_TRANSFORMS)
        self.assertEqual([t["time"] for t in txns], [15, 25])
        for t in txns:
            self.assertEqual(t["fields"]["b_mode"], 99)  # lookup: op_type 2 -> 99
            self.assertEqual(t["fields"]["gpr_masked"], 0x0F)  # mask: 0xFF & 0x0F
            self.assertEqual(t["fields"]["lanes"], [0xAA, 0xCC])  # lanes: 0xAACC split MSB-first

    def test_multi_record_emit_with_const_and_lane_fields(self):
        txns = extract.extract_transactions(self.vcd_path, PROBE_FALLING_EDGE, PROTOCOL_WITH_TRANSFORMS)
        dest_tb = {
            "subsystem": "multirecord_test",
            "variety": "file",
            "target": {
                "format": "multi_record",
                "header": "#b_mode fixed gpr lane",
                "separator": "# ---",
                "lane_count": 2,
                "fields": [
                    {"name": "b_mode", "from": "b_mode"},
                    {"name": "fixed", "const": "00"},
                    {"name": "gpr", "from": "gpr_masked", "width": 2},
                    {"name": "lane", "from": "lanes", "lane": True, "width": 2},
                ],
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "multirecord.txt"
        n = emit.emit(txns, dest_tb, out_path)
        self.assertEqual(n, 4)  # 2 transactions x 2 lanes
        self.assertEqual(
            out_path.read_text().splitlines(),
            [
                "#b_mode fixed gpr lane",
                "63 00 0f aa",
                "63 00 0f cc",
                "# ---",
                "63 00 0f aa",
                "63 00 0f cc",
            ],
        )


class FsdbToVcdScopingTest(unittest.TestCase):
    """fsdb_to_vcd's -s/-level scoping (config.yaml's optional fsdb_scope),
    added so that conversion of a full-chip capture can be limited to one
    subtree -- fsdb2vcd's cost scales with total chip signal
    count, not with what config.yaml actually declares."""

    def test_no_scopes_omits_dash_s(self):
        with unittest.mock.patch("engine.extract.subprocess.run") as run:
            extract.fsdb_to_vcd("in.fsdb", "out.vcd", fsdb2vcd_bin="/bin/fsdb2vcd")
        cmd = run.call_args[0][0]
        self.assertEqual(cmd, ["/bin/fsdb2vcd", "in.fsdb", "-o", "out.vcd"])

    def test_scopes_appended_as_repeated_dash_s(self):
        scopes = [
            {"path": "/top/a", "level": 5},
            {"path": "/top/b", "level": 3},
        ]
        with unittest.mock.patch("engine.extract.subprocess.run") as run:
            extract.fsdb_to_vcd("in.fsdb", "out.vcd", fsdb2vcd_bin="/bin/fsdb2vcd", scopes=scopes)
        cmd = run.call_args[0][0]
        self.assertEqual(
            cmd,
            ["/bin/fsdb2vcd", "in.fsdb", "-o", "out.vcd",
             "-s", "/top/a", "-level", "5",
             "-s", "/top/b", "-level", "3"],
        )

    def test_bt_et_appended_when_given(self):
        with unittest.mock.patch("engine.extract.subprocess.run") as run:
            extract.fsdb_to_vcd("in.fsdb", "out.vcd", fsdb2vcd_bin="/bin/fsdb2vcd", bt="500ns", et="1500ns")
        cmd = run.call_args[0][0]
        self.assertEqual(
            cmd,
            ["/bin/fsdb2vcd", "in.fsdb", "-o", "out.vcd", "-bt", "500ns", "-et", "1500ns"],
        )

    def test_bt_et_omitted_by_default(self):
        with unittest.mock.patch("engine.extract.subprocess.run") as run:
            extract.fsdb_to_vcd("in.fsdb", "out.vcd", fsdb2vcd_bin="/bin/fsdb2vcd")
        cmd = run.call_args[0][0]
        self.assertNotIn("-bt", cmd)
        self.assertNotIn("-et", cmd)

    def test_scopes_and_bt_et_combine(self):
        scopes = [{"path": "/top/a", "level": 5}]
        with unittest.mock.patch("engine.extract.subprocess.run") as run:
            extract.fsdb_to_vcd(
                "in.fsdb", "out.vcd", fsdb2vcd_bin="/bin/fsdb2vcd",
                scopes=scopes, bt="500ns", et="1500ns",
            )
        cmd = run.call_args[0][0]
        self.assertEqual(
            cmd,
            ["/bin/fsdb2vcd", "in.fsdb", "-o", "out.vcd",
             "-s", "/top/a", "-level", "5",
             "-bt", "500ns", "-et", "1500ns"],
        )


XVALUE_VCD = """\
$timescale 1ns $end
$scope module tb $end
$var wire 1 & clk $end
$var wire 1 ! cmd_valid $end
$var wire 3 @ op_type_x $end
$var wire 8 # gpr_mix $end
$var wire 16 % bus_mix $end
$upscope $end
$enddefinitions $end
$dumpvars
0&
0!
bxxx @
b00000000 #
b0000000000000000 %
$end
#10
1&
#15
0&
1!
bxxx @
b1111xxxx #
b10101010xxxxxxxx %
#20
1&
#25
0&
#30
1&
0!
#35
0&
"""

CONFIG_X_VALUES = {
    "subsystem": "multirecord_test",
    "clock": "tb.clk",
    "clock_edge": "falling",
    "signals": [
        {"role": "cmd_valid", "hier_path": "tb.cmd_valid", "width": 1},
        {"role": "op_type_x", "hier_path": "tb.op_type_x", "width": 3},
        {"role": "gpr_mix", "hier_path": "tb.gpr_mix", "width": 8},
        {"role": "bus_mix", "hier_path": "tb.bus_mix", "width": 16},
    ],
}

PROTOCOL_X_VALUES = {
    "subsystem": "multirecord_test",
    "protocol": "test_xvalues",
    "qualifier": {"signals": ["cmd_valid"]},
    "fields": [
        {"name": "raw_x", "source": "op_type_x"},
        {"name": "b_mode", "source": "op_type_x",
         "transform": {"type": "lookup", "table": {"0": 0, "1": 1, "2": 99}}},
        {"name": "masked_clears_x", "source": "gpr_mix", "transform": {"type": "mask", "mask": "0xF0"}},
        {"name": "masked_keeps_x", "source": "gpr_mix", "transform": {"type": "mask", "mask": "0x0F"}},
        {"name": "lanes_mixed", "source": "bus_mix", "transform": {"type": "lanes", "count": 2, "width": 8}},
    ],
}


class XValueHandlingTest(unittest.TestCase):
    """A chip-level capture can have fields that read X (undefined)
    -- e.g. a GPR-index control field that is X for the ENTIRE run (that
    instruction type never drove it) or operand fields that are X only during
    simulation warm-up.
    The engine must preserve X through transforms into the rendered hex
    output instead of crashing or silently dropping the transaction."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.vcd_path = pathlib.Path(self._tmp.name) / "xvalues.vcd"
        self.vcd_path.write_text(XVALUE_VCD)
        self.txns = extract.extract_transactions(self.vcd_path, CONFIG_X_VALUES, PROTOCOL_X_VALUES)

    def test_plain_field_stays_symbolic_when_fully_undefined(self):
        self.assertEqual(self.txns[0]["fields"]["raw_x"], "xxx")

    def test_lookup_on_undefined_selector_returns_x_sentinel(self):
        self.assertEqual(self.txns[0]["fields"]["b_mode"], "x")

    def test_mask_that_excludes_the_undefined_bits_resolves_to_a_plain_int(self):
        self.assertEqual(self.txns[0]["fields"]["masked_clears_x"], 0xF0)

    def test_mask_that_keeps_the_undefined_bits_stays_symbolic(self):
        self.assertEqual(self.txns[0]["fields"]["masked_keeps_x"], "0000xxxx")

    def test_lanes_preserve_per_lane_definedness(self):
        lanes = self.txns[0]["fields"]["lanes_mixed"]
        self.assertEqual(lanes[0], 0xAA)
        self.assertEqual(lanes[1], "xxxxxxxx")

    def test_multi_record_emit_renders_undefined_nibbles_as_zero(self):
        dest_tb = {
            "subsystem": "multirecord_test",
            "variety": "file",
            "target": {
                "format": "multi_record",
                "fields": [
                    {"name": "raw_x", "from": "raw_x", "width": 1},
                    {"name": "b_mode", "from": "b_mode", "width": 2},
                    {"name": "masked_clears_x", "from": "masked_clears_x", "width": 2},
                    {"name": "masked_keeps_x", "from": "masked_keeps_x", "width": 2},
                ],
            },
        }
        out_path = pathlib.Path(self._tmp.name) / "out.txt"
        emit.emit([self.txns[0]], dest_tb, out_path)
        line = out_path.read_text().splitlines()[0]
        self.assertEqual(line, "0 00 f0 00")


class _FakeVct:
    def __init__(self, changes):
        self.changes = changes  # [(time, value_str), ...], time-sorted
        self.idx = -1


class _FakeNpiWave:
    """Stands in for Verdi's pynpi.wave (real one needs a Verdi install +
    license, not available in a hermetic test environment) -- just enough
    of the API surface for npi_reader.read_changes to drive, backed by a
    plain {sig_name: [(time, value), ...]} dict instead of a real FSDB."""

    BinStrVal = "BINSTR"

    def __init__(self, sigs):
        self.sigs = sigs

    def init(self, prog):
        pass

    def open(self, path):
        return "FILEHANDLE"

    def close(self, f):
        pass

    def sig_by_name(self, f, name, scope):
        return name if name in self.sigs else None

    def create_vct(self, sig):
        return _FakeVct(self.sigs[sig])

    def release_vct(self, vct):
        pass

    def goto_first(self, vct):
        if not vct.changes:
            return False
        vct.idx = 0
        return True

    def goto_next(self, vct):
        vct.idx += 1
        return vct.idx < len(vct.changes)

    def goto_time(self, vct, t):
        idx = next((i for i in range(len(vct.changes) - 1, -1, -1) if vct.changes[i][0] <= t), 0)
        if not vct.changes:
            return False
        vct.idx = idx
        return True

    def vct_time(self, vct):
        return [1, vct.changes[vct.idx][0]]

    def get_value_str(self, vct, fmt, hdlt, ith):
        return vct.changes[vct.idx][1]


class NpiReaderTest(unittest.TestCase):
    """npi_reader.read_changes -- the --approach fsdbnpi backend, an
    alternative to fsdb2vcd+parse_vcd that reads a real FSDB directly via
    Verdi's NPI Python binding. Exercised here against a fake stand-in for
    that binding (see _FakeNpiWave) so this stays a hermetic unit test."""

    def _install_fake(self, sigs):
        fake = _FakeNpiWave(sigs)
        module = types.SimpleNamespace(**{
            name: getattr(fake, name)
            for name in ("init", "open", "close", "sig_by_name", "create_vct",
                         "release_vct", "goto_first", "goto_next", "goto_time",
                         "vct_time", "get_value_str")
        })
        module.BinStrVal = fake.BinStrVal
        pynpi_pkg = types.SimpleNamespace(wave=module)
        sys.modules["pynpi"] = pynpi_pkg
        sys.modules["pynpi.wave"] = module
        npi_reader._wave = None  # reset the module-level cache from any prior test
        self.addCleanup(self._uninstall_fake)

    def _uninstall_fake(self):
        sys.modules.pop("pynpi", None)
        sys.modules.pop("pynpi.wave", None)
        npi_reader._wave = None

    def test_reads_all_changes_when_no_window(self):
        self._install_fake({"a": [(0, "0"), (10, "1"), (20, "0")]})
        changes = npi_reader.read_changes("f.fsdb", ["a"])
        self.assertEqual(changes["a"], [(0, "0"), (10, "1"), (20, "0")])

    def test_missing_signal_returns_empty_list_not_a_crash(self):
        self._install_fake({"a": [(0, "0")]})
        changes = npi_reader.read_changes("f.fsdb", ["nope"])
        self.assertEqual(changes["nope"], [])

    def test_bt_seeds_carried_over_value_clamped_to_bt(self):
        # goto_time(20) lands on the LAST change at-or-before 20, i.e. (10,
        # "1") -- that carried-over value must survive (clamped to 20), or
        # anything sampled between t=20 and the next real change (30) would
        # wrongly read as undefined instead of "1".
        self._install_fake({"a": [(0, "0"), (10, "1"), (30, "0")]})
        changes = npi_reader.read_changes("f.fsdb", ["a"], bt=20)
        self.assertEqual(changes["a"], [(20, "1"), (30, "0")])

    def test_et_excludes_changes_past_it(self):
        self._install_fake({"a": [(0, "0"), (10, "1"), (30, "0")]})
        changes = npi_reader.read_changes("f.fsdb", ["a"], et=15)
        self.assertEqual(changes["a"], [(0, "0"), (10, "1")])

    def test_missing_pynpi_raises_actionable_error(self):
        sys.modules.pop("pynpi", None)
        sys.modules.pop("pynpi.wave", None)
        npi_reader._wave = None
        with self.assertRaisesRegex(RuntimeError, "PYTHONPATH"):
            npi_reader.read_changes("f.fsdb", ["a"])


class ExtractTransactionsFsdbnpiApproachTest(unittest.TestCase):
    """extract_transactions(..., approach="fsdbnpi") must run the exact same
    qualifier/field logic as the fsdb2vcd approach -- only where
    changes_by_path comes from should differ. Verified by mocking
    npi_reader.read_changes to return the same shape a real FSDB read
    would, then checking the qualifier/transform pipeline still works."""

    def test_dispatches_to_npi_reader_and_extracts_correctly(self):
        canned = {
            "tb.clk": [(0, "0"), (10, "1"), (15, "0"), (20, "1"), (25, "0")],
            "tb.valid": [(0, "0"), (10, "1"), (15, "0")],
            "tb.ready": [(0, "0"), (10, "1"), (15, "0")],
            "tb.data": [(0, "00000000"), (10, "00010001")],
        }
        config = {
            "subsystem": "fake",
            "clock": "tb.clk",
            "signals": [
                {"role": "valid", "hier_path": "tb.valid", "width": 1},
                {"role": "ready", "hier_path": "tb.ready", "width": 1},
                {"role": "data", "hier_path": "tb.data", "width": 8},
            ],
        }
        protocol = {
            "subsystem": "fake",
            "protocol": "fake",
            "qualifier": {"signals": ["valid", "ready"]},
            "fields": [{"name": "data", "source": "data"}],
        }
        with unittest.mock.patch("engine.npi_reader.read_changes", return_value=canned) as read_changes:
            txns = extract.extract_transactions(
                "unused.fsdb", config, protocol, approach="fsdbnpi", bt=5, et=100)
        read_changes.assert_called_once()
        call_kwargs = read_changes.call_args
        self.assertEqual(call_kwargs.kwargs.get("bt"), 5)
        self.assertEqual(call_kwargs.kwargs.get("et"), 100)
        self.assertEqual([t["time"] for t in txns], [10])
        self.assertEqual(txns[0]["fields"]["data"], 0x11)

    def test_unknown_approach_raises(self):
        with self.assertRaises(ValueError):
            extract.extract_transactions("x", {"clock": "c", "signals": []},
                                          {"qualifier": {"signals": []}, "fields": []},
                                          approach="bogus")


if __name__ == "__main__":
    unittest.main()
