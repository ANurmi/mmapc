import re
from pathlib import Path, PurePosixPath
from textwrap import dedent

import pytest

from mmapc_src import lint
from mmapc_src.cli import main
from mmapc_src.diagnostics import Diagnostics
from mmapc_src.targets import sv
from mmapc_src.targets.options import TargetOptions

REPO_SRC = Path(__file__).resolve().parent.parent / "src"


def generate(top: Path, name: str = "soc") -> tuple[dict[PurePosixPath, str], Diagnostics]:
    mm, diags = lint(top)
    assert diags.errors == [], [d.render() for d in diags.items]
    gen = Diagnostics()
    return sv.generate(mm, gen, TargetOptions(name=name)), gen


def write(tmp_path: Path, regions: str, bits: int = 32) -> Path:
    body = "\n".join("    " + line for line in dedent(regions).splitlines())
    path = tmp_path / "top.yml"
    path.write_text(f"memory:\n  address_bits: {bits}\n  regions:\n{body}\n")
    return path


def typedefs(text: str) -> list[str]:
    """Names of the struct typedefs in a generated package, in order."""
    return re.findall(r"^  } (\w+);$", text, re.MULTILINE)


def elaborate(sources: list[str]) -> list[str]:
    """Parse + elaborate with slang; returns error messages."""
    pytest.importorskip("pyslang")
    from pyslang.ast import Compilation
    from pyslang.pyslang import DiagnosticEngine, DiagnosticSeverity
    from pyslang.syntax import SyntaxTree

    comp = Compilation()
    for text in sources:
        comp.addSyntaxTree(SyntaxTree.fromText(text))
    engine = DiagnosticEngine(comp.sourceManager)
    errors = (DiagnosticSeverity.Error, DiagnosticSeverity.Fatal)
    return [
        engine.formatMessage(d)
        for d in comp.getAllDiagnostics()
        if engine.getSeverity(d.code, d.location) in errors
    ]


# -- helpers -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rid,expected", [("uart", "Uart"), ("i2c0", "I2c0"), ("dma_ctrl", "DmaCtrl"), ("A_b", "AB")]
)
def test_camel(rid, expected):
    assert sv.camel(rid) == expected


@pytest.mark.parametrize(
    "value,bits,expected",
    [(0x33000, 32, "32'h0003_3000"), (0, 16, "16'h0000"), (0x1F, 20, "20'h0_001F")],
)
def test_sv_hex(value, bits, expected):
    assert sv.sv_hex(value, bits) == expected


# -- repository sources ------------------------------------------------------------------


def test_repo_package_structure():
    out, diags = generate(REPO_SRC / "top.yml", name="zeroheti")
    assert diags.items == []
    assert list(out) == [PurePosixPath("zeroheti_address_map_pkg.sv")]
    text = out[PurePosixPath("zeroheti_address_map_pkg.sv")]
    assert "package zeroheti_address_map_pkg;" in text
    assert "endpackage : zeroheti_address_map_pkg" in text
    assert "  localparam int unsigned AddrWidth = 32;" in text
    # Child types precede the top-level map type, in source order.
    assert text.index("} periph_map_t;") < text.index("} core_map_t;") < text.index("} addr_map_t;")
    # PULP-style rule fields; `end_addr` is exclusive.
    assert "    logic [AddrWidth-1:0] start_addr;\n    logic [AddrWidth-1:0] end_addr;\n" in text
    assert "base" not in text and "last" not in text
    assert (
        "  localparam addr_rule_t UartAddr    = "
        "'{start_addr: 32'h0003_3000, end_addr: 32'h0003_3008};  // UART"
    ) in text
    # Open-ended region reaching the top of the 32-bit space: end truncates to 0.
    assert (
        "'{start_addr: 32'h0011_0000, end_addr: 32'h0000_0000};  // External Address Space "
        "(end_addr 0: extends to the top of the address space)"
    ) in text
    assert "    start_addr: PeriphAddr.start_addr,\n    end_addr:   PeriphAddr.end_addr,\n" in text
    assert "    num:        8,\n" in text
    assert "    num:     6,\n" in text


def test_repo_package_elaborates_with_correct_values():
    out, _ = generate(REPO_SRC / "top.yml", name="zeroheti")
    checker = dedent(
        """\
        module check;
          import zeroheti_address_map_pkg::*;
          if (AddressMap.num != 6) $error("num");
          if (AddressMap.periph.num != 8) $error("periph num");
          if (AddressMap.periph.spi.start_addr != 32'h0003_5000) $error("spi start");
          if (AddressMap.periph.spi.end_addr != 32'h0003_5100) $error("spi end");
          if (AddressMap.periph.end_addr != 32'h000B_3000) $error("periph end");
          if (AddressMap.core.start_addr != 0 || AddressMap.core.end_addr != 32'h0003_0000)
            $error("core");
          if (AddressMap.ext.end_addr != 0) $error("ext");
          if (CoreMap.dmem != DmemAddr) $error("dmem");
          if ($bits(addr_rule_t) != 2 * AddrWidth) $error("rule width");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_elaboration_catches_wrong_value():
    # Guards against the elaboration check silently passing.
    out, _ = generate(REPO_SRC / "top.yml")
    checker = "module check; import soc_address_map_pkg::*;\n"
    checker += 'if (AddressMap.num != 7) $error("num");\nendmodule\n'
    assert elaborate([*out.values(), checker]) != []


# -- nesting and widths ------------------------------------------------------------------


def test_deep_nesting_elaborates(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            """\
            - id: a
              name: A
              start: 0
              size: 0x1000
              children:
                - id: b
                  name: B
                  start: 0
                  size: 0x100
                  children:
                    - { id: c, name: C, start: 0x10, size: 0x10 }
                - { id: d, name: D, start: 0x800, size: 4 }
            """,
            bits=16,
        )
    )
    assert diags.items == []
    text = next(iter(out.values()))
    assert text.index("} b_map_t;") < text.index("} a_map_t;")
    assert "    b_map_t               b;" in text
    assert "    b:          BMap," in text
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (AddressMap.a.b.c.start_addr != 16'h0010) $error("c start");
          if (AddressMap.a.b.c.end_addr != 16'h0020) $error("c end");
          if (AddressMap.a.d.end_addr != 16'h0804) $error("d end");
          if (AddressMap.a.num != 2 || AddressMap.a.b.num != 1) $error("num");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_flat_map_without_parents(tmp_path):
    out, _ = generate(write(tmp_path, "- { id: rom, name: ROM, start: 0, size: 4K }"))
    text = next(iter(out.values()))
    assert "_map_t;" not in text.replace("addr_map_t;", "")
    assert elaborate(list(out.values())) == []


# -- name checks -------------------------------------------------------------------------


def test_keyword_id(tmp_path):
    _, diags = generate(write(tmp_path, "- { id: logic, name: L, start: 0, size: 4 }"))
    assert diags.codes() == ["sv-keyword"]


def test_child_named_like_map_field(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            """\
            - id: p
              name: P
              start: 0
              size: 0x100
              children:
                - { id: end_addr, name: B, start: 0, size: 4 }
            """,
        )
    )
    assert out == {}
    assert diags.codes() == ["sv-name-clash"]


def test_camel_case_param_clash(tmp_path):
    _, diags = generate(
        write(
            tmp_path,
            """\
            - { id: dma_ctrl, name: A, start: 0, size: 4 }
            - { id: dmaCtrl,  name: B, start: 4, size: 4 }
            """,
        )
    )
    assert diags.codes() == ["sv-name-clash"]


def test_reserved_type_clash(tmp_path):
    _, diags = generate(
        write(
            tmp_path,
            """\
            - id: addr
              name: A
              start: 0
              size: 0x100
              children:
                - { id: x, name: X, start: 0, size: 4 }
            """,
        )
    )
    assert "sv-name-clash" in diags.codes()


def test_replicated_ids_are_qualified(replicated_map):
    out, diags = generate(replicated_map)
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    for decl in [
        "localparam addr_rule_t RomAddr ",  # unique: not qualified
        "localparam addr_rule_t SubAUartAddr ",
        "localparam addr_rule_t SubBDmaCtrlAddr ",
        "localparam dma_map_t SubBDmaMap = '{",
        "localparam sub_a_map_t SubBMap = '{",
    ]:
        assert decl in text
    # Identical structs share one typedef: both DMAs, and both subsystems (named after
    # the first). Struct fields keep plain ids; the nesting follows the hierarchy.
    assert typedefs(text) == ["addr_rule_t", "dma_map_t", "sub_a_map_t", "addr_map_t"]
    assert "    dma_map_t             dma;" in text
    assert "    sub_a_map_t  sub_b;" in text
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (AddressMap.num != 3) $error("num");
          if (AddressMap.sub_a.uart.start_addr != 16'h0000) $error("a uart");
          if (AddressMap.sub_b.uart.start_addr != 16'h1000) $error("b uart");
          if (AddressMap.sub_b.dma.ctrl.end_addr != 16'h1110) $error("b ctrl");
          if (SubBDmaMap.ctrl != SubBDmaCtrlAddr) $error("b dma map");
          if (AddressMap.rom != RomAddr) $error("rom");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_identical_structs_share_a_type(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            """\
            - id: uart0
              name: UART0
              start: 0x000
              size: 0x100
              children:
                - { id: tx, name: TX, size: 4 }
                - { id: rx, name: RX, size: 4 }
            - id: uart1
              name: UART1
              start: 0x100
              size: 0x100
              children:
                - { id: tx, name: TX, size: 4 }
                - { id: rx, name: RX, size: 4 }
            - id: swapped                        # same fields, other order: own type
              name: Swapped
              start: 0x200
              size: 0x100
              children:
                - { id: rx, name: RX, size: 4 }
                - { id: tx, name: TX, size: 4 }
            - id: nested                         # child field is a struct: own type
              name: Nested
              start: 0x300
              size: 0x100
              children:
                - { id: tx, name: TX, size: 4 }
                - id: rx
                  name: RX
                  size: 8
                  children:
                    - { id: fifo, name: FIFO, size: 4 }
            """,
            bits=16,
        )
    )
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    assert typedefs(text) == [
        "addr_rule_t", "uart0_map_t", "swapped_map_t", "rx_map_t", "nested_map_t", "addr_map_t",
    ]  # fmt: skip
    assert "localparam uart0_map_t Uart1Map = '{" in text
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (AddressMap.uart1.rx.start_addr != 16'h0104) $error("uart1 rx");
          if (AddressMap.uart0.tx != Uart0TxAddr) $error("uart0 tx");
          if (AddressMap.nested.rx.fifo.start_addr != 16'h0304) $error("fifo");
          if ($bits(AddressMap.uart0) != $bits(AddressMap.uart1)) $error("same type");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_same_id_different_shapes_get_qualified_types(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            """\
            - id: a
              name: A
              start: 0x000
              size: 0x100
              children:
                - id: dma
                  name: DMA
                  size: 0x10
                  children:
                    - { id: ctrl, name: Ctrl, size: 4 }
            - id: b
              name: B
              start: 0x100
              size: 0x100
              children:
                - id: dma
                  name: DMA
                  size: 0x10
                  children:
                    - { id: ctrl, name: Ctrl, size: 4 }
                    - { id: data, name: Data, size: 4 }
            """,
            bits=16,
        )
    )
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    assert typedefs(text) == ["addr_rule_t", "a_dma_map_t", "a_map_t", "b_dma_map_t", "b_map_t",
                              "addr_map_t"]  # fmt: skip
    assert elaborate(list(out.values())) == []


def test_bad_package_name(tmp_path):
    _, diags = generate(write(tmp_path, "- { id: a, name: A, start: 0, size: 4 }"), name="my-soc")
    assert diags.codes() == ["sv-bad-name"]


# -- CLI ---------------------------------------------------------------------------------


def test_cli_default_name_is_source_stem(tmp_path):
    assert main(["-q", "-t", "sv", "-o", str(tmp_path), str(REPO_SRC / "top.yml")]) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["top_address_map_pkg.sv"]


@pytest.mark.parametrize("flag", ["-n", "--name"])
def test_cli_name(tmp_path, flag):
    argv = ["-q", "-t", "sv", flag, "zeroheti", "-o", str(tmp_path), str(REPO_SRC / "top.yml")]
    assert main(argv) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["zeroheti_address_map_pkg.sv"]


def test_cli_sv_and_lint_only_are_exclusive():
    with pytest.raises(SystemExit) as exc:
        main(["-l", "-t", "sv", str(REPO_SRC / "top.yml")])
    assert exc.value.code == 2


def test_open_ended_child_ending_below_top_keeps_exclusive_end(tmp_path):
    out, _ = generate(
        write(
            tmp_path,
            """\
            - id: p
              name: P
              start: 0x1000
              size: 0x1000
              children:
                - { id: rest, name: Rest, start: 0x1800 }
            """,
            bits=16,
        )
    )
    text = next(iter(out.values()))
    assert "'{start_addr: 16'h1800, end_addr: 16'h2000};  // Rest\n" in text


# -- replicated files: portable offsets --------------------------------------------------


def write_files(tmp_path: Path, regions: str, files: dict[str, str], bits: int = 32) -> Path:
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(dedent(text))
    return write(tmp_path, regions, bits)


def test_replicated_file_gets_offsets(uart_map):
    out, diags = generate(uart_map)
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    # One set of offset rules, relative to the start of each instance; `data` (inside
    # `fifo`) is relative to the instance too, as in the C target.
    assert (
        "  // uart.yml: offsets from the start of each instance (Uart0Addr, Uart1Addr).\n"
        "  localparam addr_rule_t UartReg0Offs = "
        "'{start_addr: 32'h0000_0000, end_addr: 32'h0000_0004};  // Register 0\n"
        "  localparam addr_rule_t UartReg1Offs = "
        "'{start_addr: 32'h0000_0004, end_addr: 32'h0000_0008};  // Register 1\n"
        "  localparam addr_rule_t UartFifoOffs = "
        "'{start_addr: 32'h0000_0100, end_addr: 32'h0000_0200};  // FIFO\n"
        "  localparam addr_rule_t UartDataOffs = "
        "'{start_addr: 32'h0000_0180, end_addr: 32'h0000_0184};  // Data\n"
    ) in text
    # Instance bases stay absolute; addresses inside the instances are composed.
    assert "localparam addr_rule_t Uart1Addr = '{start_addr: 32'h3001_0000," in text
    assert (
        "  localparam addr_rule_t Uart1FifoDataAddr = '{  // Data\n"
        "    start_addr: Uart1Addr.start_addr + UartDataOffs.start_addr,\n"
        "    end_addr:   Uart1Addr.start_addr + UartDataOffs.end_addr\n"
        "  };\n"
    ) in text
    assert "32'h3001_0180" not in text  # never flattened
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (AddressMap.uart1.reg1.start_addr != 32'h3001_0004) $error("uart1 reg1 start");
          if (AddressMap.uart1.reg1.end_addr != 32'h3001_0008) $error("uart1 reg1 end");
          if (AddressMap.uart0.fifo.data.start_addr != 32'h3000_0180) $error("uart0 data");
          if (Uart1FifoDataAddr.end_addr != 32'h3001_0184) $error("uart1 data end");
          if (Uart1FifoMap.data != Uart1FifoDataAddr) $error("uart1 fifo map");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_nested_replication_composes_offsets(tmp_path):
    # pair.yml holds two copies of sub.yml and is itself included twice.
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0x1000, size: 0x1000, children: [ { include: pair.yml } ] }
            - { id: q, name: Q, start: 0x2000, size: 0x1000, children: [ { include: pair.yml } ] }
            """,
            {
                "pair.yml": """\
                    regions:
                      - { id: x, name: X, size: 0x100, children: [ { include: sub.yml } ] }
                      - { id: y, name: Y, size: 0x100, children: [ { include: sub.yml } ] }
                    """,
                "sub.yml": "regions:\n  - { id: pad, name: Pad, size: 0x10 }\n"
                "  - { id: u, name: U, size: 4 }\n",
            },
            bits=16,
        )
    )
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    assert "// pair.yml: offsets from the start of each instance (PAddr, QAddr)." in text
    assert "each instance (PXAddr, PYAddr, QXAddr, QYAddr)." in text
    assert "localparam addr_rule_t PairYOffs = '{start_addr: 16'h0100, end_addr: 16'h0200};" in text
    assert "SubUOffs   = '{start_addr: 16'h0010, end_addr: 16'h0014};" in text
    assert "    start_addr: PAddr.start_addr + PairYOffs.start_addr,\n" in text
    assert "    start_addr: QYAddr.start_addr + SubUOffs.start_addr,\n" in text
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (AddressMap.q.y.u.start_addr != 16'h2110) $error("q.y.u start");
          if (AddressMap.q.y.u.end_addr != 16'h2114) $error("q.y.u end");
          if (AddressMap.p.x.pad.start_addr != 16'h1000) $error("p.x.pad");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []


def test_ids_repeated_within_a_replica_are_qualified_locally(tmp_path):
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: sub.yml } ] }
            - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: sub.yml } ] }
            """,
            {
                "sub.yml": """\
                    regions:
                      - { id: a, name: A, size: 0x10, children: [ { id: ctrl, name: C, size: 4 } ] }
                      - { id: b, name: B, size: 0x10, children: [ { id: ctrl, name: C, size: 4 } ] }
                    """
            },
            bits=16,
        )
    )
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    assert "localparam addr_rule_t SubACtrlOffs = '{start_addr: 16'h0000," in text
    assert "localparam addr_rule_t SubBCtrlOffs = '{start_addr: 16'h0010," in text
    assert "    end_addr:   QAddr.start_addr + SubBCtrlOffs.end_addr\n" in text
    assert elaborate(list(out.values())) == []


def test_replicas_at_different_offsets_are_rejected(tmp_path):
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - id: p
              name: P
              start: 0
              size: 0x100
              children:
                - { id: pre, name: Pre, size: 0x10 }
                - include: sub.yml
            - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: sub.yml } ] }
            """,
            {"sub.yml": "regions:\n  - { id: u, name: U, size: 4 }\n"},
        )
    )
    assert out == {}
    assert diags.codes() == ["sv-replica-mismatch"]
    assert "'p.u' is at +0x10 (size 0x4) and 'q.u' at +0x0 (size 0x4)" in diags.items[0].message


def test_replicas_with_different_sizes_are_rejected(tmp_path):
    # An open-ended region fills its wrapper, so differently sized wrappers differ.
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: sub.yml } ] }
            - { id: q, name: Q, start: 0x100, size: 0x200, children: [ { include: sub.yml } ] }
            """,
            {"sub.yml": "regions:\n  - { id: u, name: U, start: 0 }\n"},
        )
    )
    assert out == {}
    assert diags.codes() == ["sv-replica-mismatch"]


def test_offset_name_clash_across_replicated_files(tmp_path):
    # Two replicated files with the same stem in different directories.
    regs = "regions:\n  - { id: r0, name: R0, size: 4 }\n"
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: a/uart.yml } ] }
            - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: a/uart.yml } ] }
            - { id: r, name: R, start: 0x200, size: 0x100, children: [ { include: b/uart.yml } ] }
            - { id: s, name: S, start: 0x300, size: 0x100, children: [ { include: b/uart.yml } ] }
            """,
            {"a/uart.yml": regs, "b/uart.yml": regs},
        )
    )
    assert out == {}
    assert diags.codes() == ["sv-name-clash"]
    assert "'UartR0Offs'" in diags.items[0].message


def test_offset_name_must_be_an_identifier(tmp_path):
    _, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: 2x.yml } ] }
            - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: 2x.yml } ] }
            """,
            {"2x.yml": "regions:\n  - { id: u, name: U, size: 4 }\n"},
        )
    )
    assert diags.codes() == ["sv-bad-name"]


def test_replicated_region_at_top_of_space_truncates(tmp_path):
    out, diags = generate(
        write_files(
            tmp_path,
            """\
            - { id: p, name: P, start: 0xE000, size: 0x1000, children: [ { include: sub.yml } ] }
            - { id: q, name: Q, start: 0xF000, children: [ { include: sub.yml } ] }
            """,
            {"sub.yml": "regions:\n  - { id: u, name: U, start: 0x800, size: 0x800 }\n"},
            bits=16,
        )
    )
    assert diags.items == []
    text = out[PurePosixPath("soc_address_map_pkg.sv")]
    assert "localparam addr_rule_t QUAddr = '{  // U (end_addr 0: extends to the top" in text
    checker = dedent(
        """\
        module check;
          import soc_address_map_pkg::*;
          if (QUAddr.start_addr != 16'hF800 || QUAddr.end_addr != 0) $error("q.u");
          if (PUAddr.end_addr != 16'hF000) $error("p.u");
        endmodule
        """
    )
    assert elaborate([*out.values(), checker]) == []
