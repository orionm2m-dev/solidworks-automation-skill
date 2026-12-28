"""Text property of a second interface of a COM object that lives in another process.

A SOLIDWORKS object may implement several dual interfaces: a decal is IDecal and IRenderMaterial. From another process IDispatch::Invoke
of any of them goes to the main one, so the properties of the others are unknown there, whatever QueryInterface was called before. They
can be read only through the table of methods of the interface; its layout is taken from the registered type library of the release."""
from functools import lru_cache


SLDWORKS_TYPELIB_ID = "{83A33D31-27C5-11CE-BFD4-00400513BB57}"  # its major version is the one of SOLIDWORKS, 34 for 2026


@lru_cache(maxsize=32)
def _getter_offset(library_id, major, iid, name):
    """Byte offset of the property getter in the table of methods of the interface."""
    import pythoncom
    import pywintypes

    library = pythoncom.LoadRegTypeLib(pywintypes.IID(library_id), major, 0, 0)
    if library.GetLibAttr()[3] != major:  # a newer registered library could have another layout
        raise RuntimeError(f"Version {major} of the type library {library_id} is not registered")
    info = library.GetTypeInfoOfGuid(pywintypes.IID(iid))
    for index in range(info.GetTypeAttr().cFuncs):
        function = info.GetFuncDesc(index)
        if function.invkind == pythoncom.INVOKE_PROPERTYGET and info.GetNames(function.memid)[0] == name:
            if function.args or function.rettype[0] != pythoncom.VT_BSTR:
                raise TypeError(f"{name} is not a plain text property")
            return function.oVft
    raise AttributeError(f"{name} is not in interface {iid}")


@lru_cache(maxsize=32)
def _interface(iid):
    """comtypes keeps every interface class for good, so there is one per IID."""
    from comtypes import GUID, IUnknown

    return type("SecondInterface", (IUnknown,), {"_iid_": GUID(iid), "_methods_": []})


def read_text(obj, library, iid, name):
    """Text property `name` of the interface `iid` that the pywin32 object `obj` also implements; library = (type library id, major version)."""
    import ctypes

    from comtypes import BSTR

    from scripts.sw_cam_comtypes import _marshal_pywin32_unknown

    offset = _getter_offset(*library, iid, name)
    pointer = _marshal_pywin32_unknown(obj).QueryInterface(_interface(iid))
    getter = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.POINTER(BSTR))(offset // ctypes.sizeof(ctypes.c_void_p), name)
    value = BSTR()
    getter(pointer, ctypes.byref(value))  # raises on a failure code
    return value.__ctypes_from_outparam__() or ""
