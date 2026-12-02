import gc
import time
import weakref

import pytest
from pydantic import BaseModel

from ingenialink.enums.register import ByteOrder, RegDtype
from ingenialink.exceptions import ILValueError
from ingenialink.utils._utils import convert_bytes_to_dtype, convert_dtype_to_bytes, weak_lru
from ingenialink.utils.event import create_event
from ingenialink.utils.timeout import Timeout


@pytest.mark.parametrize(
    "byts, value, dtype",
    [
        (b"\x03", 3, RegDtype.U8),
        (b"\x75\x00", 0x0075, RegDtype.U16),
        (b"\x35\x23", 0x2335, RegDtype.U16),
        (b"\x34\x12\x75\x45", 0x45751234, RegDtype.U32),
        (b"\xf2", -14, RegDtype.S8),
        (b"\x75\xf0", -3979, RegDtype.S16),
        (b"\x35\x23", 0x2335, RegDtype.S16),
        (b"\x34\x12\x75\x45", 0x45751234, RegDtype.S32),
        (b"\x00\x00\x0a\x42", 34.5, RegDtype.FLOAT),
        (b"\x74\x68\x61\x74\x27\x73\x20\x61\x20\x74\x65\x73\x74", "that's a test", RegDtype.STR),
        (bytes(512), bytes(512), RegDtype.BYTE_ARRAY_512),
    ],
)
def test_bytes_dtype_conversions(byts, value, dtype):
    assert convert_bytes_to_dtype(byts, dtype) == value

    assert convert_dtype_to_bytes(value, dtype) == byts


def test_float_conversion_uses_big_endian_byte_order():
    data = b"\x42\x0a\x00\x00"
    value = 34.5

    assert convert_bytes_to_dtype(
        data,
        RegDtype.FLOAT,
        ByteOrder.BIG,
    ) == pytest.approx(value)

    assert (
        convert_dtype_to_bytes(
            value,
            RegDtype.FLOAT,
            ByteOrder.BIG,
        )
        == data
    )


def test_null_terminated_string():
    assert (
        convert_bytes_to_dtype(
            b"\x74\x68\x61\x74\x27\x73\x20\x67\x6f\x6f\x64\x00\xca\xca", RegDtype.STR
        )
        == "that's good"
    )


def test_convert_bytes_to_dtype_wrong_string():
    wrong_data = b"\xff\xff\xff\xff\xff\x00"
    with pytest.raises(ILValueError):
        convert_bytes_to_dtype(wrong_data, RegDtype.STR)


class ExpensiveCalculator:
    def __init__(self, factor):
        self.factor = factor
        self.calls = 0

    @weak_lru(maxsize=32)
    def compute(self, x):
        self.calls += 1
        return x * self.factor


def test_weak_lru_cache():
    calc = ExpensiveCalculator(10)

    result1 = calc.compute(5)
    result2 = calc.compute(5)

    # The compute method is called only once
    assert calc.calls == 1

    assert result1 == 50
    assert result2 == 50


def test_weak_lru_cache_is_independent_per_instance():
    """Each instance computes its own result, so caches are not shared."""
    first = ExpensiveCalculator(10)
    second = ExpensiveCalculator(10)

    first.compute(5)
    second.compute(5)

    assert first.calls == 1
    assert second.calls == 1


def test_weak_lru_methods_on_same_instance_do_not_share_cache():
    """Two weak_lru methods on one instance keep separate results."""

    class TwoMethods:
        @weak_lru()
        def double(self, x: int) -> int:
            return x * 2

        @weak_lru()
        def triple(self, x: int) -> int:
            return x * 3

    obj = TwoMethods()

    assert obj.double(2) == 4
    assert obj.triple(2) == 6


def test_weak_lru_does_not_keep_instance_alive():
    """Cached results must not keep the instance alive after the caller drops it."""
    calc = ExpensiveCalculator(10)
    calc.compute(5)
    calc_ref = weakref.ref(calc)

    del calc
    gc.collect()

    assert calc_ref() is None


def test_weak_lru_method_is_accepted_by_pydantic_model():
    """A pydantic model may declare a weak_lru method without a schema error."""

    class Model(BaseModel):
        @weak_lru()
        def compute(self) -> int:
            return 1

    assert Model().compute() == 1


def test_timeout():
    with Timeout(2) as timeout:
        assert timeout.elapsed_time_s < 0.5
        assert timeout.elapsed_time_s >= 0
        assert timeout.remaining_time_s <= 2
        assert timeout.remaining_time_s > 1.5
        assert not timeout.has_expired

        time.sleep(1.5)
        assert timeout.elapsed_time_s >= 1.5
        assert timeout.remaining_time_s <= 0.5
        assert not timeout.has_expired

        time.sleep(1)

        assert timeout.elapsed_time_s >= 2.5
        assert timeout.remaining_time_s == 0
        assert timeout.has_expired


def test_create_event():
    """Test the create_event factory function and pub/sub functionality."""
    observers, publisher = create_event(str)

    call_log1 = []
    call_log2 = []

    def callback1(message: str) -> None:
        call_log1.append(message)

    def callback2(message: str) -> None:
        call_log2.append(message)

    # Subscribe multiple
    observers.subscribe(callback1)
    observers.subscribe(callback2)

    # Publish
    publisher.notify("hello")
    publisher.notify("world")

    # Check calls
    assert call_log1 == ["hello", "world"]
    assert call_log2 == ["hello", "world"]

    # Unsubscribe one
    observers.unsubscribe(callback1)

    # Publish again
    publisher.notify("again")

    # Check only callback2 was called
    assert call_log1 == ["hello", "world"]  # No new calls
    assert call_log2 == ["hello", "world", "again"]

    # Unsubscribe the last
    observers.unsubscribe(callback2)

    # Publish, no calls
    publisher.notify("final")

    assert call_log1 == ["hello", "world"]
    assert call_log2 == ["hello", "world", "again"]


def test_create_event_callback_exception_handling():
    """Ensure that an exception in one subscriber doesn't stop others."""
    observers, publisher = create_event(int)

    calls = []

    def bad(x: int) -> None:
        calls.append(("bad", x))
        raise RuntimeError("boom")

    def good(x: int) -> None:
        calls.append(("good", x))

    observers.subscribe(bad)
    observers.subscribe(good)

    # Should not raise; publisher must catch exceptions internally
    publisher.notify(42)

    assert calls == [("bad", 42), ("good", 42)]
