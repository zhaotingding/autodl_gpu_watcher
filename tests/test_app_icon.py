import ctypes
from ctypes import wintypes
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from PIL import Image, ImageOps
from autodl_watcher.icon_assets import SIZES, load_icon, save_shortcut


def authored_icon(path, colors=((16, "#ef2030"), (32, "#2050ed"), (256, "#19b560"))):
    frames = [Image.new("RGBA", (size, size), color) for size, color in colors]
    frames[-1].save(path, format="ICO", sizes=[im.size for im in frames], append_images=frames[:-1])
    return frames


def native_icon(handle):
    user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    assert handle, "Shell 未返回图标句柄"
    class Info(ctypes.Structure):
        _fields_=[('fIcon',wintypes.BOOL),('x',wintypes.DWORD),('y',wintypes.DWORD),('mask',wintypes.HBITMAP),('color',wintypes.HBITMAP)]
    class Bitmap(ctypes.Structure):
        _fields_=[('type',wintypes.LONG),('width',wintypes.LONG),('height',wintypes.LONG),('row',wintypes.LONG),('planes',wintypes.WORD),('bits',wintypes.WORD),('pixels',ctypes.c_void_p)]
    class Header(ctypes.Structure):
        _fields_=[('size',wintypes.DWORD),('width',wintypes.LONG),('height',wintypes.LONG),('planes',wintypes.WORD),('bits',wintypes.WORD),('compression',wintypes.DWORD),('image_size',wintypes.DWORD),('x',wintypes.LONG),('y',wintypes.LONG),('used',wintypes.DWORD),('important',wintypes.DWORD)]
    user.GetIconInfo.argtypes=[wintypes.HICON,ctypes.POINTER(Info)]
    gdi.GetObjectW.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p]
    gdi.GetDIBits.argtypes=[wintypes.HDC,wintypes.HBITMAP,wintypes.UINT,wintypes.UINT,ctypes.c_void_p,ctypes.c_void_p,wintypes.UINT]
    gdi.CreateCompatibleDC.argtypes=[wintypes.HDC];gdi.CreateCompatibleDC.restype=wintypes.HDC
    gdi.DeleteObject.argtypes=[wintypes.HANDLE];gdi.DeleteDC.argtypes=[wintypes.HDC]
    info=Info();assert user.GetIconInfo(handle,ctypes.byref(info))
    dc=gdi.CreateCompatibleDC(None)
    try:
        bitmap=Bitmap();assert gdi.GetObjectW(info.color,ctypes.sizeof(bitmap),ctypes.byref(bitmap))
        header=Header(ctypes.sizeof(Header),bitmap.width,-bitmap.height,1,32,0,0,0,0,0,0)
        data=ctypes.create_string_buffer(bitmap.width*bitmap.height*4)
        assert gdi.GetDIBits(dc,info.color,0,bitmap.height,data,ctypes.byref(header),0)
        image=Image.frombytes('RGBA',(bitmap.width,bitmap.height),data.raw,'raw','BGRA')
    finally:
        gdi.DeleteDC(dc);gdi.DeleteObject(info.color);gdi.DeleteObject(info.mask)
    return image, {'handle':int(handle),'source':'Shell resource','size':list(image.size)}


def shell_icon(path, small=False):
    class Info(ctypes.Structure):
        _fields_=[('icon',wintypes.HICON),('index',ctypes.c_int),('attributes',wintypes.DWORD),('display',wintypes.WCHAR*260),('type',wintypes.WCHAR*80)]
    shell=ctypes.windll.shell32
    shell.SHGetFileInfoW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(Info),wintypes.UINT,wintypes.UINT]
    shell.SHGetFileInfoW.restype=ctypes.c_size_t
    info=Info();assert shell.SHGetFileInfoW(str(path),0,ctypes.byref(info),ctypes.sizeof(info),0x100 | int(small))
    try:
        return native_icon(info.icon)
    finally:
        ctypes.windll.user32.DestroyIcon.argtypes=[wintypes.HICON]
        ctypes.windll.user32.DestroyIcon(info.icon)


class IconImportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name).resolve()  # Windows Shell 会把临时目录的 8.3 别名展开。
    def tearDown(self): self.temp.cleanup()

    def test_ico_keeps_original_bytes_and_authored_small_frames(self):
        path=self.folder/'多帧.ico';original=authored_icon(path)
        data,frames,description=load_icon(path)
        self.assertEqual(data,path.read_bytes())
        by_size={im.size:im for im in frames}
        for frame in original:self.assertEqual(by_size[frame.size].tobytes(),frame.tobytes())
        self.assertIn('ICO原样保留',description)

    def test_png_sizes_aspect_alpha_and_direct_source_conversion(self):
        source=Image.new('RGBA',(400,180))
        for x in range(400):
            for y in range(180):source.putpixel((x,y),(x%256,y%256,(x+y)%256,128))
        path=self.folder/'source.png';source.save(path)
        data,frames,_=load_icon(path)
        with Image.open(BytesIO(data)) as icon:
            self.assertEqual(icon.ico.sizes(),{(s,s) for s in SIZES})
            for size in SIZES:
                decoded=icon.ico.getimage((size,size)).convert('RGBA')
                fitted=ImageOps.contain(source,(size,size),Image.Resampling.LANCZOS)
                expected=Image.new('RGBA',(size,size));expected.alpha_composite(fitted,((size-fitted.width)//2,(size-fitted.height)//2))
                self.assertEqual(decoded.tobytes(),expected.tobytes())
                self.assertEqual(decoded.getpixel((0,0))[3],0)
                self.assertEqual(decoded.getpixel((size//2,size//2))[3],128)

    def test_bad_or_other_format_is_rejected(self):
        path=self.folder/'bad.ico';path.write_bytes(b'not an icon')
        with self.assertRaises(OSError):load_icon(path)
        path=self.folder/'other.jpg';Image.new('RGB',(16,16)).save(path)
        with self.assertRaisesRegex(ValueError,'ICO或PNG'):load_icon(path)

    @unittest.skipUnless(os.name=='nt','Windows快捷方式')
    def test_shortcut_reads_back_target_and_icon(self):
        for suffix in ("", "🔧"):
            with self.subTest(suffix=suffix):
                self.check_shortcut(suffix)

    def check_shortcut(self, suffix):
        exe = self.folder / f"带空格 app{suffix}.exe"
        exe.write_bytes(b"test only; never execute")
        icon = self.folder / f"author{suffix}.ico"
        authored_icon(icon)
        conda = self.folder / f"Conda install{suffix}/Scripts/conda.exe"
        conda.parent.mkdir(parents=True)
        conda.touch()
        arguments = ["--env", "autodl-dev", "--conda", str(conda)]
        link = self.folder / f"测试入口{suffix}.lnk"
        save_shortcut(link, exe, icon, arguments=arguments)
        # 用 Windows 外壳独立读回落盘的 .lnk，覆盖系统代码页之外的路径。
        env = dict(os.environ, AUTODL_LINK=str(link))
        command = """
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new()
$folder=(New-Object -ComObject Shell.Application).NameSpace([IO.Path]::GetDirectoryName($env:AUTODL_LINK))
$shortcut=$folder.ParseName([IO.Path]::GetFileName($env:AUTODL_LINK)).GetLink
$icon=''
$index=$shortcut.GetIconLocation([ref]$icon)
@{target=$shortcut.Path;icon=$icon+','+$index;working=$shortcut.WorkingDirectory;arguments=$shortcut.Arguments} | ConvertTo-Json -Compress
"""
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                env=env, capture_output=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
                                check=True, timeout=30)
        value = json.loads(result.stdout)
        self.assertEqual(value["arguments"], subprocess.list2cmdline(arguments))
        self.assertEqual(value["target"], str(exe))
        icon_path, index = value["icon"].rsplit(",", 1)
        self.assertEqual(index, "0")
        self.assertTrue(Path(icon_path).samefile(icon))
        if str(icon).encode("mbcs", errors="replace").decode("mbcs") == str(icon):
            self.assertEqual(icon_path, str(icon))
        self.assertEqual(value["working"], str(self.folder))
        for small,color in ((True,(239,32,48)),(False,(32,80,237))):
            image,meta=shell_icon(link,small)
            self.assertEqual(image.getpixel((image.width//2,image.height//2))[:3],color,meta)


if __name__=='__main__':unittest.main()
