# mmapc

A YAML-based memory map compiler.

## Setup

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

## Usage

```
mmapc [-l | -t {c,sv,doc,md,svd,ipxact}] [-o OUTPUT_DIR] [-n NAME] [-d FILE] [-a BITS] [-q] [--werror] source
```

Every run lints the sources first. If there are errors, mmapc prints them as `file:line:col` messages, exits with status 1 and writes nothing.

```sh
uv run mmapc -l src/top.yml                  # lint and print the resolved memory map
uv run mmapc -t c src/top.yml                # C headers: build/top.h, build/core.h, ...
uv run mmapc -t sv -n soc src/top.yml        # SystemVerilog: build/soc_address_map_pkg.sv
uv run mmapc -t doc src/top.yml              # memmap drawing config: build/top_memmap.yaml
uv run mmapc -t md src/top.yml               # Markdown tables: build/top_memory_map.md
uv run mmapc -t svd -n zeroheti src/top.yml  # CMSIS-SVD: build/zeroheti.svd
uv run mmapc -t ipxact -n zeroheti src/top.yml  # IP-XACT: build/zeroheti.ipxact.xml
```

| Option | Meaning |
| --- | --- |
| `-l`, `--lint-only` | Only check the sources and print the map. This is also what happens when `-t` isn't given. |
| `-t`, `--target {c,sv,doc,md,svd,ipxact}` | Generate artifacts instead of printing the map. Can't be combined with `-l`. |
| `-o`, `--output-dir DIR` | Where generated files go (default: `build`). |
| `-n`, `--name NAME` | Design name used to name artifacts (default: the source file's name without extension). |
| `-d`, `--directives FILE` | memmap settings for the `doc` target (see below). Only allowed with `-t doc`. |
| `-a`, `--address-bits BITS` | Address width when the source has only `regions:` (default: 32). Ignored, with a warning if it differs, when the source sets `address_bits`. |
| `-q`, `--quiet` | Don't print the map or the list of written files. |
| `--werror` | Treat warnings as errors. |

## Source format

```yaml
# top.yml
memory:
  address_bits: 32
  regions:
    - { id: bootrom, name: BootROM, start: 0x00030000, size: 12K }
    - { id: ext,     name: External, start: 0x00110000 }   # no size: runs to the end of its parent or of the address space
    - include: peripherals.yml                             # path relative to this file

# peripherals.yml
regions:
  - id: periph
    name: Peripherals
    start: 0x00033000
    size: 512K
    children:
      - { id: uart, name: UART, start: 0x00033000, size: 8 }
      - { id: spi,  name: SPI,  size: 4K }   # no start: placed right after 'uart'
```

A file with only `regions:`, like `peripherals.yml` above, can also be the source given to `mmapc`. This lets you check or generate artifacts for one part of the map by itself, e.g. `mmapc -a 32 src/peripherals.yml`. The address width comes from `-a` (default 32). Its regions may leave out `start`, as children can; the first one then starts at 0.

- A child region can leave out `start` if it gives a `size`. It's then placed right after the previous sibling in source order, or at the parent's start if it's the first child. Top-level regions always need a `start`.

- A `start` is always an absolute address, in every file, including included ones.

- A file can be included more than once. This is the preferred way to instantiate a peripheral several times: include it under one region per instance. Because `start`s are absolute, a file that ends up instantiated more than once (directly, or because a file that includes it is) can't contain any; lint reports `replicated-start`. Give every region a `size` instead, and they are laid out in source order from the start of the region the file is included under (padding gaps with explicit filler regions):

  ```yaml
  # top.yml
      - { id: uart0, name: UART0, start: 0x30000000, size: 64K, children: [ { include: uart.yml } ] }
      - { id: uart1, name: UART1, start: 0x30010000, size: 64K, children: [ { include: uart.yml } ] }
  # uart.yml
  regions:
    - { id: reg0, name: Register 0, size: 4 }   # at the start of uart0 / uart1
    - { id: reg1, name: Register 1, size: 4 }   # right after reg0
  ```

- `id` must be a valid identifier and unique among its siblings. Regions under different parents may share an id, so you can include the same subsystem file under several parents. The hierarchy tells them apart, e.g. `sub_a.uart` and `sub_b.uart`. `name` is a free-form label.
- Generated names keep the plain id when no other region uses it. An id used more than once is qualified with its path in flat namespaces: `SUB_A_UART_BASE` in C (for files included only once; see below), `SubAUartAddr` in SystemVerilog and `sub_a_uart` in memmap. Adding a second region with an existing id therefore renames the generated names of both.
- Numbers can be decimal, `0x` hex or `0b` binary, optionally with `_` separators and a `K`/`M`/`G` suffix (powers of 1024).
- Lint checks that regions don't overlap their siblings and stay within their parent and the address space. It also rejects sizes of zero, unknown or duplicate keys, and include cycles.

## Generated output

- **`c`**: one header per source file, with `#include`s mirroring the source includes. Each region gets a `<ID>_BASE` macro, e.g. `#define UART_BASE 0x00033000UL`. A source file included more than once is not resolved to addresses. The including header only gets the instance bases, and the shared file's header gets one set of `<FILE>_<ID>_OFFS` offsets, relative to the start of the region it is included under. For example, `uart.yml` included under `uart0` and `uart1` gives `UART0_BASE`/`UART1_BASE` in `top.h` and `UART_REG0_OFFS` etc. in `uart.h`, so an address is `UART1_BASE + UART_REG0_OFFS`. Offset ids are only qualified if they repeat within the file (`SUB_DMA_CTRL_OFFS`). Every copy must place its regions at the same offsets from its parent; otherwise generation fails with `c-replica-mismatch`.
- **`sv`**: a single `<NAME>_address_map_pkg` package. Each region gets an `addr_rule_t` localparam `{start_addr, end_addr}`, and regions with children also get nested `<id>_map_t` structs. Regions whose structs would have identical fields share one typedef, so a subsystem instantiated twice gets one set of struct types. If the regions sharing a type have different ids, the type is named after the first one. These all combine into the top-level `AddressMap`. `end_addr` is exclusive. For a region that reaches the top of the address space, it wraps to `0`. As in the C target, a source file included more than once is not flattened: it gets one set of `<File><Id>Offs` rules (`{start_addr, end_addr}` relative to the start of the region it is included under), and each instance's `<Id>Addr` is built from them, e.g. `Uart1Reg0Addr = '{start_addr: Uart1Addr.start_addr + UartReg0Offs.start_addr, end_addr: Uart1Addr.start_addr + UartReg0Offs.end_addr}`. Offsets and sizes must match across copies; otherwise generation fails with `sv-replica-mismatch`.

- **`doc`**: a single `<NAME>_memmap.yaml` config for [memmap](https://github.com/iharhl/memmap), which draws datasheet-style memory map images. Every region gets an explicit `start` and `size`. By default the drawing has the title `<NAME> memory map` and zooms into every region with children. Render it with:

  ```sh
  memmap render build/top_memmap.yaml -o top.svg   # or .png/.pdf with memmap[raster]
  ```

  memmap is a dev dependency, so `uv run memmap ...` works after `uv sync`.

- **`md`**: a single `<NAME>_memory_map.md` with GitHub-flavored Markdown tables (name, id, start, inclusive end, size): one for the top-level regions, then a section with a table of children for each region that has them. Siblings are in address order, as in `mmapc -l`.
- **`svd`**: a single `<NAME>.svd` [CMSIS-SVD](https://open-cmsis-pack.github.io/svd-spec/) device description (schema 1.3) with no registers. Each leaf region (one without children) becomes a peripheral, e.g. `UART` with base address `0x00033000` and an address block covering the region. Its parent region becomes the peripheral's `groupName`. Regions with children aren't peripherals themselves, since they would overlap their children. A leaf with the same id and size as an earlier one, as in a subsystem included twice, is written as `derivedFrom` that one. `<NAME>` must be a valid SVD identifier.
- **`ipxact`**: a single `<NAME>.ipxact.xml` IP-XACT component (IEEE 1685-2022) with one memory map that keeps the hierarchy. Top-level regions become `addressBlock`s and their children nested `registerFile`s (with no registers) at offsets relative to their parent. Regions with children whose layout is identical, like a subsystem included twice, share a `typeIdentifier`. The VLNV is `mmapc:mmapc:<NAME>:1.0`.

### memmap directives (`-d`)

Settings that only matter for the drawing go in a separate YAML file, so the memory map sources stay tool-neutral:

```yaml
figure: { title: zeroHETI address map, footer: ZH-MM-1, legend: true }
view:                                   # e.g. which regions to zoom into, labels, scale
  expand: [periph]
  defaults: { labels: { size: true } }
style: { palette: datasheet }
memory: { check_alignment: true }       # only check_alignment, fill_gaps
regions:                                # keyed by mmapc region path (periph.uart), or by id if unique
  bootrom: { color: "#ffe0b0", note: Read-only }
  ext:     { name: "External\nAddress Space" }   # only name, color, note, kind, sectors
```

```sh
uv run mmapc -t doc -n zeroheti -d src/doc.yml src/top.yml   # src/doc.yml is a commented example
```

`figure`, `view` and `style` are merged over the defaults: mappings merge key by key, and anything else (including lists like `view.expand`) replaces the default. Their contents are passed through as-is and memmap checks them; run `memmap schema` for every key. `memory` and `regions` can't change where regions are, so the drawing always matches the sources. mmapc reports unknown keys and regions in the directives file as errors and writes nothing. It also reports an error when a plain id matches several regions.

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
