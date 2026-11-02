from Cython.Build import cythonize
from setuptools import Extension, setup

extension = Extension(
    name="ingenialink.tsn._native",
    sources=[
        "ingenialink/tsn/_native.pyx",
        "ingenialink/tsn/tsn_backend.c",
    ],
    include_dirs=["ingenialink/tsn"],
    define_macros=[("Py_LIMITED_API", "0x030B0000")],
    py_limited_api=True,
    language="c",
)

setup(
    ext_modules=cythonize([extension], language_level="3"),
)
