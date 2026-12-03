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
    env = os.environ.copy()
    env.update(AUTODL_LINK=str(target), AUTODL_EXE=str(executable), AUTODL_ICON=str(icon),
               AUTODL_ARGS=subprocess.list2cmdline(list(arguments)))  # Windows 参数单独保存，保留解释器路径中的空格。
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = "$ErrorActionPreference='Stop'; $w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut($env:AUTODL_LINK); $s.TargetPath=$env:AUTODL_EXE; $s.Arguments=$env:AUTODL_ARGS; $s.WorkingDirectory=Split-Path -LiteralPath $env:AUTODL_EXE; $s.IconLocation=$env:AUTODL_ICON+',0'; $s.Save()"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", command], env=env,
                            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
    if result.returncode:
        raise OSError("快捷方式创建失败，请检查保存目录")
