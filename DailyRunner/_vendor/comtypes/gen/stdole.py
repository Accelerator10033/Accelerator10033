from enum import IntFlag

import comtypes.gen._00020430_0000_0000_C000_000000000046_0_2_0 as __wrapper_module__
from comtypes.gen._00020430_0000_0000_C000_000000000046_0_2_0 import (
    OLE_XSIZE_HIMETRIC, COMMETHOD, FontEvents, Default, IDispatch,
    OLE_COLOR, Gray, Unchecked, _lcid, IEnumVARIANT, OLE_OPTEXCLUSIVE,
    OLE_YSIZE_CONTAINER, OLE_YSIZE_HIMETRIC, Library,
    OLE_XSIZE_CONTAINER, IPicture, StdPicture, FONTITALIC,
    OLE_CANCELBOOL, EXCEPINFO, dispid, FONTNAME, IUnknown,
    FONTUNDERSCORE, OLE_YPOS_PIXELS, FONTSTRIKETHROUGH,
    OLE_YPOS_HIMETRIC, Color, BSTR, DISPMETHOD, typelib_path, IFont,
    Font, GUID, FONTSIZE, OLE_YPOS_CONTAINER, OLE_XSIZE_PIXELS,
    OLE_YSIZE_PIXELS, FONTBOLD, OLE_XPOS_CONTAINER, Monochrome,
    OLE_XPOS_HIMETRIC, IPictureDisp, IFontDisp, Checked, Picture,
    OLE_HANDLE, VARIANT_BOOL, VgaColor, _check_version,
    IFontEventsDisp, OLE_ENABLEDEFAULTBOOL, HRESULT, DISPPARAMS,
    DISPPROPERTY, StdFont, OLE_XPOS_PIXELS, CoClass
)


class OLE_TRISTATE(IntFlag):
    Unchecked = 0
    Checked = 1
    Gray = 2


class LoadPictureConstants(IntFlag):
    Default = 0
    Monochrome = 1
    VgaColor = 2
    Color = 4


__all__ = [
    'OLE_YPOS_HIMETRIC', 'Color', 'OLE_XSIZE_HIMETRIC',
    'typelib_path', 'LoadPictureConstants', 'FontEvents', 'IFont',
    'Font', 'Default', 'OLE_COLOR', 'Gray', 'FONTSIZE',
    'OLE_TRISTATE', 'OLE_YPOS_CONTAINER', 'Unchecked',
    'OLE_XSIZE_PIXELS', 'OLE_YSIZE_PIXELS', 'FONTBOLD',
    'OLE_XPOS_CONTAINER', 'OLE_OPTEXCLUSIVE', 'OLE_YSIZE_CONTAINER',
    'OLE_YSIZE_HIMETRIC', 'Library', 'Monochrome',
    'OLE_XSIZE_CONTAINER', 'OLE_XPOS_HIMETRIC', 'IPicture',
    'StdPicture', 'IPictureDisp', 'FONTITALIC', 'IFontDisp',
    'Checked', 'Picture', 'OLE_CANCELBOOL', 'OLE_HANDLE', 'VgaColor',
    'IFontEventsDisp', 'OLE_ENABLEDEFAULTBOOL', 'FONTNAME', 'StdFont',
    'FONTUNDERSCORE', 'OLE_XPOS_PIXELS', 'OLE_YPOS_PIXELS',
    'FONTSTRIKETHROUGH'
]

