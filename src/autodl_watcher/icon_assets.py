"""构建器和 Electron 共用的图标转换与 Windows 快捷方式。"""
from io import BytesIO
import os
from pathlib import Path
import subprocess

from PIL import Image, ImageOps


SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def load_icon(path):
    data = Path(path).read_bytes()
    with Image.open(BytesIO(data)) as source:
        if source.format == "ICO":
            frames = [source.ico.frame(i).convert("RGBA") for i in range(len(source.ico.entry))]
            return data, frames, "ICO原样保留 · " + "、".join(f"{f.width}×{f.height}" for f in frames)
        if source.format != "PNG":
            raise ValueError("请选择ICO或PNG图标")
        original = source.convert("RGBA")
    frames = []
    for size in SIZES:
        # 每档直接从原图生成，居中透明补边，不裁切、不拉伸。
        fitted = ImageOps.contain(original, (size, size), Image.Resampling.LANCZOS)
        frame = Image.new("RGBA", (size, size))
        frame.alpha_composite(fitted, ((size - fitted.width) // 2, (size - fitted.height) // 2))
        frames.append(frame)
    output = BytesIO()
    frames[-1].save(output, format="ICO", sizes=[(s, s) for s in SIZES], append_images=frames[:-1])
    return output.getvalue(), frames, f"PNG原图 {original.width}×{original.height} · 已生成 " + "、".join(map(str, SIZES))


def save_shortcut(target, executable, icon, *, arguments=()):
    """另存用户选择的快捷方式，不覆盖其它入口或修改任务栏固定项。"""
    if os.name != "nt":
        raise ValueError("启动快捷方式仅支持Windows")
    if not executable.is_file():
        raise ValueError("未找到所选轻量启动器，请重新构建后再导出快捷方式")
    import ctypes
    from ctypes import wintypes
    from uuid import UUID

    # IShellLinkW 使用 Unicode 路径。WScript.Shell 会把系统代码页之外的字符替换成问号。
    shell_link = UUID("00021401-0000-0000-c000-000000000046").bytes_le
    link_id = UUID("000214f9-0000-0000-c000-000000000046").bytes_le
    file_id = UUID("0000010b-0000-0000-c000-000000000046").bytes_le
    ole = ctypes.OleDLL("ole32")
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None  # 该方法没有 HRESULT，不能把返回寄存器当作错误码。
    link, file = ctypes.c_void_p(), ctypes.c_void_p()

    # 按 Windows SDK 的 IShellLinkW / IPersistFile 方法顺序绑定，HRESULT 失败交给 ctypes 处理。
    def method(index, name, *types):
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, *types)(index, name)

    # 部分 Windows 图标提取器仍按本机代码页打开 ICO。仅在路径会失真时使用同一文件的短名称。
    icon_path = str(icon)
    if icon_path.encode("mbcs", errors="replace").decode("mbcs") != icon_path:
        short = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(icon_path, short, len(short))
        if 0 < length < len(short) and Path(short.value).samefile(icon):
            icon_path = short.value

    release = ctypes.WINFUNCTYPE(wintypes.ULONG)(2, "Release")
    ole.CoInitialize(None)
    try:
        ole.CoCreateInstance(shell_link, None, 1, link_id, ctypes.byref(link))
        method(20, "SetPath", wintypes.LPCWSTR)(link, str(executable))
        method(9, "SetWorkingDirectory", wintypes.LPCWSTR)(link, str(executable.parent))
        method(11, "SetArguments", wintypes.LPCWSTR)(link, subprocess.list2cmdline(list(arguments)))
        method(17, "SetIconLocation", wintypes.LPCWSTR, ctypes.c_int)(link, icon_path, 0)
        method(0, "QueryInterface", ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p))(
            link, file_id, ctypes.byref(file))
        method(6, "Save", wintypes.LPCWSTR, wintypes.BOOL)(file, str(target), True)
    finally:
        if file:
            release(file)
        if link:
            release(link)
        ole.CoUninitialize()
