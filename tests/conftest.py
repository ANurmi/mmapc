from pathlib import Path
from textwrap import dedent

import pytest

# One subsystem file instantiated twice: `uart`, `dma` and `ctrl` each appear under both
# `sub_a` and `sub_b`, told apart only by the hierarchy. `rom` is unique.
REPLICATED_TOP = """\
memory:
  address_bits: 16
  regions:
    - id: sub_a
      name: Subsystem A
      start: 0x0000
      size: 0x1000
      children:
        - include: sub.yml
    - id: sub_b
      name: Subsystem B
      start: 0x1000
      size: 0x1000
      children:
        - include: sub.yml
    - { id: rom, name: ROM, start: 0x2000, size: 0x100 }
"""

REPLICATED_SUB = """\
regions:
  - { id: uart, name: UART, size: 0x100 }
  - id: dma
    name: DMA
    size: 0x100
    children:
      - { id: ctrl, name: Control, size: 0x10 }
"""


@pytest.fixture
def replicated_map(tmp_path: Path) -> Path:
    """A map whose subsystem file is included under two parents; returns its top file."""
    (tmp_path / "sub.yml").write_text(dedent(REPLICATED_SUB))
    top = tmp_path / "top.yml"
    top.write_text(dedent(REPLICATED_TOP))
    return top


# The preferred way to instantiate a peripheral several times: one file, included under one
# wrapper region per instance. A replicated file has no `start`s (they would be absolute
# addresses): its regions are placed in source order from the wrapper's start.
UART_TOP = """\
memory:
  address_bits: 32
  regions:
    - { id: imem,  name: Instruction Memory, start: 0x10000000, size: 64K }
    - { id: dmem,  name: Data Memory,        start: 0x20000000, size: 64K }
    - id: uart0
      name: UART0
      start: 0x30000000
      size: 64K
      children:
        - include: uart.yml
    - id: uart1
      name: UART1
      start: 0x30010000
      size: 64K
      children:
        - include: uart.yml
"""

UART_SUB = """\
regions:
  - { id: reg0, name: Register 0, size: 4 }   # at the wrapper's start
  - { id: reg1, name: Register 1, size: 4 }   # right after reg0
  - id: fifo
    name: FIFO
    size: 0x100
    children:
      - { id: ctrl, name: Control, size: 4 }
      - { id: data, name: Data, size: 4 }
"""


@pytest.fixture
def uart_map(tmp_path: Path) -> Path:
    """`uart.yml` included under `uart0` and `uart1`; returns the top file."""
    (tmp_path / "uart.yml").write_text(dedent(UART_SUB))
    top = tmp_path / "top.yml"
    top.write_text(dedent(UART_TOP))
    return top
