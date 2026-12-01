"""A peripheral file included under several parents works end to end, with every target."""

import pytest

from mmapc_src import lint
from mmapc_src.diagnostics import Diagnostics
from mmapc_src.targets import TARGETS
from mmapc_src.targets.options import TargetOptions


@pytest.mark.parametrize("target", sorted(TARGETS))
def test_every_target_accepts_a_replicated_peripheral(uart_map, target):
    mm, diags = lint(uart_map)
    assert diags.items == [], [d.render() for d in diags.items]
    gen = Diagnostics()
    out = TARGETS[target](mm, gen, TargetOptions(name="soc"))
    assert gen.errors == [], [d.render() for d in gen.items]
    assert out
