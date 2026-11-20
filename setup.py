import platform
import sys

from setuptools import Extension, setup


IS_LINUX_AARCH64 = (
    sys.platform.startswith("linux")
    and platform.machine().lower() == "aarch64"
)

ext_modules = []
cmdclass = {}

if IS_LINUX_AARCH64:
    from Cython.Build import cythonize
    from wheel.bdist_wheel import bdist_wheel as _bdist_wheel

    class bdist_wheel(_bdist_wheel):
        def finalize_options(self) -> None:
            super().finalize_options()
            self.py_limited_api = "cp311"

    extension = Extension(
        name="ingenialink.tsn._native",
        sources=[
            "ingenialink/tsn/_native.pyx",
            "ingenialink/tsn/tsn_backend.c",
            "ingenialink/tsn/tsn_timespec.c",
            "ingenialink/tsn/tsn_clock_sync.c",
            "ingenialink/tsn/tsn_hw_timestamp.c",
            "ingenialink/tsn/tsn_tx_correlation.c",
            "ingenialink/tsn/tsn_tx_collector.c",
        ],
        include_dirs=["ingenialink/tsn"],
        define_macros=[
            ("Py_LIMITED_API", "0x030B0000"),  # Use Python 3.11 as the Stable ABI floor
        ],
        py_limited_api=True,
        extra_compile_args=["-pthread"],
        extra_link_args=["-pthread"],
        language="c",
    )

    ext_modules = cythonize([extension], language_level="3")
    cmdclass["bdist_wheel"] = bdist_wheel


setup(
    ext_modules=ext_modules,
    cmdclass=cmdclass,
)
