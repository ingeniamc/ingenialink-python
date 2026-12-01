import functools
import logging
import struct
import warnings
from typing import Any, Callable, Generic, Optional, TypeVar, Union, cast
from xml.etree import ElementTree

import ingenialogger

from ingenialink.enums.register import ByteOrder, RegDtype
from ingenialink.exceptions import ILValueError

logger = ingenialogger.get_logger(__name__)

POLLING_MAX_TRIES = 5  # Seconds

# Mapping type -> [Number of bytes, signedness]
dtype_value: dict[RegDtype, tuple[int, bool]] = {
    RegDtype.U8: (1, False),
    RegDtype.S8: (1, True),
    RegDtype.U16: (2, False),
    RegDtype.S16: (2, True),
    RegDtype.U32: (4, False),
    RegDtype.S32: (4, True),
    RegDtype.U64: (8, False),
    RegDtype.S64: (8, True),
    RegDtype.FLOAT: (4, True),
    RegDtype.BOOL: (1, False),
}

dtype_length_bits: dict[RegDtype, int] = {
    RegDtype.U8: 8,
    RegDtype.S8: 8,
    RegDtype.U16: 16,
    RegDtype.S16: 16,
    RegDtype.U32: 32,
    RegDtype.S32: 32,
    RegDtype.U64: 64,
    RegDtype.S64: 64,
    RegDtype.FLOAT: 32,
    RegDtype.BOOL: 1,
    RegDtype.BYTE_ARRAY_512: 512 * 8,
}

VALID_BIT_REGISTER_VALUES = [0, 1, True, False]


def deprecated(
    custom_msg: Optional[str] = None, new_func_name: Optional[str] = None
) -> Callable[..., Any]:
    """Deprecated decorator.

    This is a decorator which can be used to mark functions as deprecated.
    It will result in a warning being emitted when the function is used. We use
    this decorator instead of any deprecation library because all libraries raise
    a DeprecationWarning but since by default this warning is hidden, we use this
    decorator to manually activate DeprecationWarning and turning it off after
    the warn has been done.

    Returns:
        wrapped method.
    """

    def wrap(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapped_method(*args: Any, **kwargs: Any) -> Any:
            warnings.simplefilter("always", DeprecationWarning)  # Turn off filter
            msg = f'Call to deprecated function "{func.__name__}".'
            if new_func_name:
                msg += f' Please, use "{new_func_name}" function instead.'
            if custom_msg:
                msg = custom_msg
            warnings.warn(msg, category=DeprecationWarning, stacklevel=2)
            warnings.simplefilter("ignore", DeprecationWarning)  # Reset filter
            return func(*args, **kwargs)

        return wrapped_method

    return wrap


_T = TypeVar("_T")


class _WeakLRUDescriptor(Generic[_T]):
    """Descriptor that creates an independent LRU cache per instance."""

    def __init__(
        self,
        func: Callable[..., _T],
        *,
        maxsize: Optional[int],
        typed: bool,
    ) -> None:
        self._func = func
        self._maxsize = maxsize
        self._typed = typed
        self._cache_attribute: Optional[str] = None
        functools.update_wrapper(self, func)  # type: ignore[arg-type]

    def __set_name__(self, owner: type[Any], name: str) -> None:
        """Store the attribute name used to keep the per-instance cache.

        Args:
            owner: class that owns the descriptor.
            name: attribute name of the decorated method.
        """
        self._cache_attribute = f"__weak_lru_cache_{name}"

    def __get__(self, instance: Any, owner: Optional[type[Any]] = None) -> Any:
        """Return the cached method bound to the given instance.

        Args:
            instance: instance the method is accessed from.
            owner: class of the instance.

        Returns:
            The per-instance cached method, or the descriptor when accessed through the class.

        Raises:
            RuntimeError: if the descriptor was not initialized by its owner class.
        """
        if instance is None:
            return self
        if self._cache_attribute is None:
            raise RuntimeError("weak_lru descriptor has not been initialized")
        try:
            return instance.__dict__[self._cache_attribute]
        except KeyError:
            pass
        bound_method = self._func.__get__(instance, owner)
        cached_method = functools.lru_cache(maxsize=self._maxsize, typed=self._typed)(bound_method)
        instance.__dict__[self._cache_attribute] = cached_method
        return cached_method


def weak_lru(
    maxsize: Optional[int] = 128, typed: bool = False
) -> Callable[[Callable[..., _T]], Callable[..., _T]]:
    """Cache method results using an independent LRU cache per instance.

    The cache is stored on the instance, not on the class, so the cache never keeps
    the instance alive. Use it on instance methods instead of `functools.lru_cache`.

    Args:
        maxsize: maximum number of entries kept per instance. None means unbounded.
        typed: if True, arguments of different types are cached separately.

    Returns:
        decorator that wraps the method with a per-instance cache.
    """

    def decorator(func: Callable[..., _T]) -> Callable[..., _T]:
        return cast("Callable[..., _T]", _WeakLRUDescriptor(func, maxsize=maxsize, typed=typed))

    return decorator


class _WeakLRUProperty(property):
    """Property whose getter result is cached per instance."""

    def __init__(
        self,
        func: Callable[..., _T],
        *,
        maxsize: Optional[int],
        typed: bool,
    ) -> None:
        super().__init__(func)
        self._descriptor = _WeakLRUDescriptor(func, maxsize=maxsize, typed=typed)

    def __set_name__(self, owner: type[Any], name: str) -> None:
        self._descriptor.__set_name__(owner, name)

    def __get__(self, instance: Any, owner: Optional[type[Any]] = None) -> Any:
        if instance is None:
            return self
        return self._descriptor.__get__(instance, owner)()


def weak_lru_property(
    *, maxsize: Optional[int] = 128, typed: bool = False
) -> Callable[[Callable[..., _T]], _WeakLRUProperty]:
    """Create a property whose value is cached per instance.

    Use this instead of stacking `@property` over `@weak_lru()`, which raises
    `TypeError` because the descriptor is not callable.

    Args:
        maxsize: maximum number of entries kept per instance. None means unbounded.
        typed: if True, arguments of different types are cached separately.

    Returns:
        decorator that wraps the getter with a per-instance cache.
    """

    def decorator(func: Callable[..., _T]) -> _WeakLRUProperty:
        return _WeakLRUProperty(func, maxsize=maxsize, typed=typed)

    return decorator


class DisableLogger:
    """Context manager to disable all logs."""

    def __enter__(self) -> None:
        logging.disable(logging.CRITICAL)

    def __exit__(self, *args: Any) -> None:
        logging.disable(logging.NOTSET)


def to_ms(s: Union[int, float]) -> int:
    """Convert from seconds to milliseconds.

    Args:
        s: Value in seconds.

    Returns:
        Value in milliseconds.
    """
    return int(s * 1e3)


def remove_xml_subelement(element: ElementTree.Element, subelement: ElementTree.Element) -> None:
    """Removes a subelement from the given element the element contains the subelement.

    Args:
        element: Element to be extracted from.
        subelement: Element to be extracted.
    """
    if subelement is not None and subelement in element:
        element.remove(subelement)


def pop_element(dictionary: dict[str, Any], element: str) -> None:
    """Pops an element from a dictionary only if it is contained in it.

    Args:
        dictionary: Dictionary containing all the elements
        element: Element to be popped from the dictionary.
    """
    if element in dictionary:
        dictionary.pop(element)


def cleanup_register(register: ElementTree.Element) -> None:
    """Clean a register element.

    Cleans a ElementTree register to remove all
    unnecessary fields for a configuration file.

    Args:
        register: Register to be cleaned.
    """
    labels = register.find("./Labels")
    reg_range = register.find("./Range")
    enums = register.find("./Enumerations")

    if labels:
        remove_xml_subelement(register, labels)
    if enums:
        remove_xml_subelement(register, enums)
    if reg_range:
        remove_xml_subelement(register, reg_range)

    pop_element(register.attrib, "desc")
    pop_element(register.attrib, "cat_id")
    pop_element(register.attrib, "pdo_access")
    pop_element(register.attrib, "units")
    pop_element(register.attrib, "address_type")

    register.text = ""


def convert_ip_to_int(ip: str) -> int:
    """Converts a string type IP to its integer value.

    Args:
        ip: IP to be converted.

    Returns:
        IP in integer form.
    """
    split_ip = ip.split(".")
    drive_ip1 = int(split_ip[0]) << 24
    drive_ip2 = int(split_ip[1]) << 16
    drive_ip3 = int(split_ip[2]) << 8
    drive_ip4 = int(split_ip[3])
    return drive_ip1 + drive_ip2 + drive_ip3 + drive_ip4


def convert_int_to_ip(int_ip: int) -> str:
    """Converts an integer type IP to its string form.

    Args:
        int_ip: IP to be converted.

    Returns:
        IP in string form.
    """
    drive_ip1 = (int_ip >> 24) & 0x000000FF
    drive_ip2 = (int_ip >> 16) & 0x000000FF
    drive_ip3 = (int_ip >> 8) & 0x000000FF
    drive_ip4 = int_ip & 0x000000FF
    return f"{drive_ip1}.{drive_ip2}.{drive_ip3}.{drive_ip4}"


REG_VALUE = Union[float, int, str, bytes]


def convert_bytes_to_dtype(
    data: bytes, dtype: RegDtype, byte_order: ByteOrder = ByteOrder.LITTLE
) -> REG_VALUE:
    """Convert data in bytes to corresponding dtype.

    Bytes have to be ordered in LSB.

    Args:
        data: data to convert
        dtype: output dtype
        byte_order: byte order of the data

    Returns:
        Value formatted in data type

    Raises:
        ILValueError: If data can't be decoded in utf-8
    """
    signed = False
    if dtype in dtype_value:
        bytes_length, signed = dtype_value[dtype]
        data = data[:bytes_length]

    if dtype == RegDtype.FLOAT:
        [value] = struct.unpack(
            f"{_struct_byte_order(byte_order)}f",
            data,
        )
        if not isinstance(value, float):
            raise ILValueError(f"Data could not be converted to float. Obtained: {value}")
    elif dtype == RegDtype.STR:
        try:
            value = data.split(b"\x00")[0].decode("utf-8")
        except UnicodeDecodeError as e:
            raise ILValueError(f"Can't decode {e.object!r} to utf-8 string") from e
    elif dtype == RegDtype.BYTE_ARRAY_512:
        return data
    else:
        value = int.from_bytes(data, byte_order.value, signed=signed)
    if dtype == RegDtype.BOOL:
        value = bool(value)
    if not isinstance(value, (int, float, str)):
        raise ILValueError(f"Bad data type: {type(value)}")
    return value


def convert_dtype_to_bytes(
    data: REG_VALUE, dtype: RegDtype, byte_order: ByteOrder = ByteOrder.LITTLE
) -> bytes:
    """Convert data in dtype to bytes.

    Bytes will be ordered in LSB.

    Args:
        data: Data to convert.
        dtype: Data type.
        byte_order: byte order of the data

    Returns:
        Value formatted to bytes

    Raises:
        ValueError: if the data has an invalid value.
    """
    if (
        dtype == RegDtype.BOOL
        and data not in VALID_BIT_REGISTER_VALUES
        and not isinstance(data, bytes)
    ):
        raise ValueError(f"Invalid value. Expected values: {VALID_BIT_REGISTER_VALUES}, got {data}")
    if dtype == RegDtype.BYTE_ARRAY_512:
        if not isinstance(data, bytes):
            raise ValueError(f"Expected data of type bytes, but got {type(data)}")
        return data
    if dtype == RegDtype.FLOAT:
        if not isinstance(data, (float, int)):
            raise ValueError(f"Expected data of type float, but got {type(data)}")
        return struct.pack(
            f"{_struct_byte_order(byte_order)}f",
            float(data),
        )
    if dtype == RegDtype.STR:
        if not isinstance(data, str):
            raise ValueError(f"Expected data of type string, but  got {type(data)}")
        return data.encode("utf_8")
    if not isinstance(data, int):
        raise ValueError(f"Expected data of type int, but {type(data)}")
    bytes_length, signed = dtype_value[dtype]
    data_bytes = data.to_bytes(bytes_length, byteorder=byte_order.value, signed=signed)
    return data_bytes


def _struct_byte_order(byte_order: ByteOrder) -> str:
    """Return the struct format prefix for a byte order.

    Args:
        byte_order: Byte order to convert.

    Returns:
        Struct format prefix for the given byte order.

    Raises:
        ValueError: If the byte order is unsupported.

    """
    if byte_order == ByteOrder.LITTLE:
        return "<"
    if byte_order == ByteOrder.BIG:
        return ">"
    raise ValueError(f"Unsupported byte order: {byte_order}")
