import shutil
import subprocess
from pathlib import Path, PurePosixPath
from textwrap import dedent

import pytest

from mmapc_src import lint
from mmapc_src.cli import main
from mmapc_src.diagnostics import Diagnostics
from mmapc_src.targets import c
from mmapc_src.targets.options import TargetOptions

REPO_SRC = Path(__file__).resolve().parent.parent / "src"
CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")


def generate(top: Path) -> tuple[dict[PurePosixPath, str], Diagnostics]:
    mm, diags = lint(top)
    assert diags.errors == [], [d.render() for d in diags.items]
    gen = Diagnostics()
    return c.generate(mm, gen, TargetOptions(name="top")), gen


def write(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(dedent(text))
    return tmp_path / "top.yml"


def top(regions: str, bits: int = 32) -> str:
    body = "\n".join("    " + line for line in dedent(regions).splitlines())
    return f"memory:\n  address_bits: {bits}\n  regions:\n{body}\n"


def test_repo_one_header_per_source():
    out, diags = generate(REPO_SRC / "top.yml")
    assert diags.items == []
    assert sorted(map(str, out)) == ["core.h", "peripherals.h", "top.h"]
    top_h = out[PurePosixPath("top.h")]
    assert '#include "peripherals.h"\n#include "core.h"' in top_h
    assert "#ifndef MMAPC_TOP_H" in top_h
    assert "#define EXT_BASE     0x00110000UL  /* External Address Space */" in top_h
    periph = out[PurePosixPath("peripherals.h")]
    assert "#define UART_BASE   0x00033000UL  /* UART */" in periph
    assert "#define MTIMER_BASE 0x00033100UL  /* Machine Timer */" in periph
    assert "_SIZE" not in "".join(out.values())
    assert "UART" not in out[PurePosixPath("core.h")]


@pytest.mark.skipif(CC is None, reason="no C compiler")
def test_repo_headers_compile_with_correct_values(tmp_path):
    assert main(["-q", "-t", "c", "-o", str(tmp_path), str(REPO_SRC / "top.yml")]) == 0
    src = tmp_path / "check.c"
    src.write_text(
        dedent(
            """\
            #include "top.h"
            #include "top.h" /* include guards */
            _Static_assert(CORE_BASE == 0u, "core");
            _Static_assert(DMEM_BASE == 0x20000u, "dmem");
            _Static_assert(SPI_BASE == 0x35000u, "spi");
            _Static_assert(MBX_BASE == 0x108000u, "mbx");
            _Static_assert(EXT_BASE == 0x110000u, "ext");
            """
        )
    )
    subprocess.run(
        [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic", "-fsyntax-only",
         f"-I{tmp_path}", str(src)],
        check=True,
    )  # fmt: skip


def test_subdirectory_includes_are_relative(tmp_path):
    out, _ = generate(
        write(
            tmp_path,
            {
                "top.yml": top("- include: sub/a.yml\n"),
                "sub/a.yml": "regions:\n  - include: b.yml\n",
                "sub/b.yml": "regions:\n  - { id: b, name: B, start: 0, size: 4 }\n",
            },
        )
    )
    assert sorted(map(str, out)) == ["sub/a.h", "sub/b.h", "top.h"]
    assert '#include "sub/a.h"' in out[PurePosixPath("top.h")]
    assert '#include "b.h"' in out[PurePosixPath("sub/a.h")]
    assert "#ifndef MMAPC_SUB_B_H" in out[PurePosixPath("sub/b.h")]


def test_wide_values_use_ull(tmp_path):
    out, _ = generate(
        write(
            tmp_path, {"top.yml": top("- { id: hi, name: Hi, start: 0x100000000, size: 4K }", 40)}
        )
    )
    text = out[PurePosixPath("top.h")]
    assert "#define HI_BASE 0x0100000000ULL  /* Hi */" in text


def test_comment_terminator_in_name_is_escaped(tmp_path):
    out, _ = generate(
        write(tmp_path, {"top.yml": top("- { id: a, name: 'A */ B', start: 0, size: 4 }")})
    )
    assert "A * / B" in out[PurePosixPath("top.h")]


def test_case_insensitive_id_clash(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            {
                "top.yml": top(
                    """\
                    - { id: uart, name: A, start: 0, size: 4 }
                    - { id: UART, name: B, start: 4, size: 4 }
                    """
                )
            },
        )
    )
    assert out == {}
    assert diags.codes() == ["c-name-clash"]


def test_replicated_file_gets_one_set_of_offsets(replicated_map):
    out, diags = generate(replicated_map)
    assert diags.items == []
    top_h, sub_h = out[PurePosixPath("top.h")], out[PurePosixPath("sub.h")]
    assert "#define SUB_A_BASE 0x0000UL  /* Subsystem A */" in top_h
    assert "#define SUB_B_BASE 0x1000UL  /* Subsystem B */" in top_h
    assert "#define ROM_BASE   0x2000UL  /* ROM */" in top_h
    # One set of instance-relative offsets, not one block of addresses per instance.
    assert sub_h.split("#define MMAPC_SUB_H\n", 1)[1] == dedent(
        """
        /* Offsets from the base of each instance: SUB_A_BASE, SUB_B_BASE. */

        #define SUB_UART_OFFS 0x000UL  /* UART */

        #define SUB_DMA_OFFS  0x100UL  /* DMA */
        #define SUB_CTRL_OFFS 0x100UL  /* Control */

        #endif /* MMAPC_SUB_H */
        """
    )
    assert "_BASE" not in sub_h.split("*/", 2)[2]


@pytest.mark.skipif(CC is None, reason="no C compiler")
def test_replicated_offsets_compile_with_correct_values(replicated_map, tmp_path):
    out_dir = tmp_path / "gen"
    assert main(["-q", "-t", "c", "-o", str(out_dir), str(replicated_map)]) == 0
    src = tmp_path / "check.c"
    src.write_text(
        dedent(
            """\
            #include "top.h"
            _Static_assert(SUB_A_BASE + SUB_UART_OFFS == 0x0000u, "sub_a.uart");
            _Static_assert(SUB_B_BASE + SUB_UART_OFFS == 0x1000u, "sub_b.uart");
            _Static_assert(SUB_B_BASE + SUB_DMA_OFFS == 0x1100u, "sub_b.dma");
            _Static_assert(SUB_B_BASE + SUB_CTRL_OFFS == 0x1100u, "sub_b.dma.ctrl");
            """
        )
    )
    subprocess.run(
        [CC, "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic", "-fsyntax-only",
         f"-I{out_dir}", str(src)],
        check=True,
    )  # fmt: skip


def test_replicated_peripheral_example(tmp_path):
    # The layout of example.txt: top.h holds only instance bases, uart.h one set of offsets.
    tops = """\
        - { id: imem,  name: IMEM,  start: 0x10000000, size: 64K }
        - { id: dmem,  name: DMEM,  start: 0x20000000, size: 64K }
        - { id: uart0, name: UART0, start: 0x30000000, size: 64K, children: [{include: uart.yml}] }
        - { id: uart1, name: UART1, start: 0x30010000, size: 64K, children: [{include: uart.yml}] }
        """
    uart = """\
        regions:
          - { id: reg0, name: R0, size: 4 }
          - { id: reg1, name: R1, size: 4 }
          - { id: reg2, name: R2, size: 4 }
        """
    out, diags = generate(write(tmp_path, {"top.yml": top(tops), "uart.yml": uart}))
    assert diags.items == []
    assert (
        dedent(
            """\
            #define IMEM_BASE  0x10000000UL  /* IMEM */
            #define DMEM_BASE  0x20000000UL  /* DMEM */
            #define UART0_BASE 0x30000000UL  /* UART0 */
            #define UART1_BASE 0x30010000UL  /* UART1 */
            """
        )
        in out[PurePosixPath("top.h")]
    )
    uart_h = out[PurePosixPath("uart.h")]
    assert (
        dedent(
            """\
            #define UART_REG0_OFFS 0x0UL  /* R0 */
            #define UART_REG1_OFFS 0x4UL  /* R1 */
            #define UART_REG2_OFFS 0x8UL  /* R2 */
            """
        )
        in uart_h
    )
    assert "_BASE " not in uart_h


def test_single_nested_include_stays_absolute(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            {
                "top.yml": top(
                    """\
                    - id: p
                      name: P
                      start: 0x100
                      size: 0x100
                      children:
                        - include: sub.yml
                    """
                ),
                "sub.yml": "regions:\n  - { id: u, name: U, size: 4 }\n",
            },
        )
    )
    assert diags.items == []
    assert "#define U_BASE 0x00000100UL  /* U */" in out[PurePosixPath("sub.h")]


def test_nested_replication_composes_offsets(tmp_path):
    # pair.yml holds two copies of sub.yml and is itself included twice.
    sub = "regions:\n  - { id: pad, name: Pad, size: 0x10 }\n  - { id: u, name: U, size: 4 }\n"
    pair = """\
        regions:
          - { id: x, name: X, size: 0x100, children: [ { include: sub.yml } ] }
          - { id: y, name: Y, size: 0x100, children: [ { include: sub.yml } ] }
        """
    tops = """\
        - { id: p, name: P, start: 0x1000, size: 0x1000, children: [ { include: pair.yml } ] }
        - { id: q, name: Q, start: 0x2000, size: 0x1000, children: [ { include: pair.yml } ] }
        """
    out, diags = generate(write(tmp_path, {"top.yml": top(tops), "pair.yml": pair, "sub.yml": sub}))
    assert diags.items == []
    pair_h, sub_h = out[PurePosixPath("pair.h")], out[PurePosixPath("sub.h")]
    assert "instance: P_BASE, Q_BASE." in pair_h
    assert "#define PAIR_X_OFFS 0x000UL  /* X */" in pair_h
    assert "#define PAIR_Y_OFFS 0x100UL  /* Y */" in pair_h
    assert "instance: PAIR_X_OFFS, PAIR_Y_OFFS." in sub_h
    assert "#define SUB_U_OFFS   0x10UL  /* U */" in sub_h  # Q_BASE + PAIR_Y_OFFS + SUB_U_OFFS


def test_ids_repeated_within_a_replica_are_qualified_locally(tmp_path):
    sub = """\
        regions:
          - { id: a, name: A, size: 0x10, children: [ { id: ctrl, name: C, size: 4 } ] }
          - { id: b, name: B, size: 0x10, children: [ { id: ctrl, name: C, size: 4 } ] }
        """
    tops = """\
        - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: sub.yml } ] }
        - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: sub.yml } ] }
        """
    out, diags = generate(write(tmp_path, {"top.yml": top(tops), "sub.yml": sub}))
    assert diags.items == []
    sub_h = out[PurePosixPath("sub.h")]
    assert "#define SUB_A_CTRL_OFFS 0x00UL  /* C */" in sub_h
    assert "#define SUB_B_CTRL_OFFS 0x10UL  /* C */" in sub_h


def test_replicas_at_different_offsets_are_rejected(tmp_path):
    tops = """\
        - id: p
          name: P
          start: 0
          size: 0x100
          children:
            - { id: pre, name: Pre, size: 0x10 }
            - include: sub.yml
        - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: sub.yml } ] }
        """
    sub = "regions:\n  - { id: u, name: U, size: 4 }\n"
    out, diags = generate(write(tmp_path, {"top.yml": top(tops), "sub.yml": sub}))
    assert out == {}
    assert diags.codes() == ["c-replica-mismatch"]
    assert "'p.u' is at +0x10 and 'q.u' at +0x0" in diags.items[0].message


def test_offset_name_clash_across_replicated_files(tmp_path):
    # Two replicated files with the same stem in different directories.
    tops = """\
        - { id: p, name: P, start: 0x000, size: 0x100, children: [ { include: a/uart.yml } ] }
        - { id: q, name: Q, start: 0x100, size: 0x100, children: [ { include: a/uart.yml } ] }
        - { id: r, name: R, start: 0x200, size: 0x100, children: [ { include: b/uart.yml } ] }
        - { id: s, name: S, start: 0x300, size: 0x100, children: [ { include: b/uart.yml } ] }
        """
    regs = "regions:\n  - { id: reg, name: Reg, size: 4 }\n"
    files = {"top.yml": top(tops), "a/uart.yml": regs, "b/uart.yml": regs}
    out, diags = generate(write(tmp_path, files))
    assert out == {}
    assert diags.codes() == ["c-name-clash"]
    assert "'UART_REG_OFFS'" in diags.items[0].message


def test_qualified_name_clash(tmp_path):
    out, diags = generate(
        write(
            tmp_path,
            {
                "top.yml": top(
                    """\
                    - id: p
                      name: P
                      start: 0
                      size: 0x100
                      children:
                        - { id: x, name: X, size: 4 }
                    - { id: x,   name: X2,  start: 0x100, size: 4 }
                    - { id: p_x, name: P_X, start: 0x104, size: 4 }   # same as p.x qualified
                    """
                )
            },
        )
    )
    assert out == {}
    assert diags.codes() == ["c-name-clash"]
    assert "'p.x' and 'p_x'" in diags.items[0].message


def test_cli_writes_headers(tmp_path, capsys):
    out_dir = tmp_path / "gen"
    assert main(["-t", "c", "-o", str(out_dir), str(REPO_SRC / "top.yml")]) == 0
    assert sorted(p.name for p in out_dir.iterdir()) == ["core.h", "peripherals.h", "top.h"]
    captured = capsys.readouterr()
    assert captured.out == ""  # no map printout when generating artifacts
    assert captured.err.count("mmapc: wrote") == 3


def test_cli_quiet_target_is_silent(tmp_path, capsys):
    assert main(["-q", "-t", "c", "-o", str(tmp_path), str(REPO_SRC / "top.yml")]) == 0
    assert capsys.readouterr() == ("", "")


def test_cli_lint_only_and_target_are_exclusive(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["-l", "-t", "c", str(REPO_SRC / "top.yml")])
    assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_cli_unknown_target(capsys):
    with pytest.raises(SystemExit):
        main(["-t", "rust", str(REPO_SRC / "top.yml")])


def test_cli_no_output_on_lint_error(tmp_path):
    bad = write(tmp_path, {"top.yml": top("- { id: a, name: A, start: 0, size: 0 }")})
    out_dir = tmp_path / "gen"
    assert main(["-t", "c", "-o", str(out_dir), str(bad)]) == 1
    assert not out_dir.exists()


def test_cli_lint_only_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["-l", "-q", str(REPO_SRC / "top.yml")]) == 0
    assert list(tmp_path.iterdir()) == []


def test_replicated_peripheral_with_register_offsets(uart_map):
    out, diags = generate(uart_map)
    assert diags.items == []
    uart_h = out[PurePosixPath("uart.h")]
    for line in [
        "#define UART_REG0_OFFS 0x0UL  /* Register 0 */",
        "#define UART_REG1_OFFS 0x4UL  /* Register 1 */",
        "#define UART_FIFO_OFFS 0x8UL  /* FIFO */",
        "#define UART_CTRL_OFFS 0x8UL  /* Control */",
        "#define UART_DATA_OFFS 0xCUL  /* Data */",
    ]:
        assert line in uart_h
    top_h = out[PurePosixPath("top.h")]
    assert "#define UART0_BASE 0x30000000UL  /* UART0 */" in top_h
    assert "#define UART1_BASE 0x30010000UL  /* UART1 */" in top_h
