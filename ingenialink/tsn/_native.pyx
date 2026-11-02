cdef extern from "tsn_backend.h":
    int tsn_backend_add(int left, int right)


def add(int left, int right):
    """Return the sum calculated by the native TSN backend test function."""
    return tsn_backend_add(left, right)
