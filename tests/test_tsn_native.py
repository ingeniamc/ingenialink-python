import platform
import sys
from importlib import import_module

import pytest


IS_LINUX_AARCH64 = sys.platform.startswith("linux") and platform.machine().lower() == "aarch64"


@pytest.mark.skipif(
    not IS_LINUX_AARCH64,
    reason="The TSN native extension is available only on Linux AArch64.",
)
def test_native_add() -> None:
    tsn = import_module("ingenialink.tsn")

    assert tsn.add(2, 3) == 5
