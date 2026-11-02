import platform
import sys

import pytest


IS_LINUX_AARCH64 = sys.platform.startswith("linux") and platform.machine().lower() == "aarch64"

if not IS_LINUX_AARCH64:
    pytest.skip(
        "The TSN native extension is available only on Linux AArch64.",
        allow_module_level=True,
    )

from ingenialink.tsn import add  # noqa: E402


def test_native_add() -> None:
    assert add(2, 3) == 5
