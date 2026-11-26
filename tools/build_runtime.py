# -*- coding: utf-8 -*-
"""重建自包含运行时 runtime/（base Python + 砸豆必需依赖）。

一般无需运行：分发包已自带 runtime。仅当主项目 .venv 升级依赖后，
需要把新版依赖同步进分发包时才用。需在开发机上运行（能访问主项目 .venv）。

用法（在任意位置）：
    python tools/build_runtime.py [主项目.venv的Lib/site-packages路径] [输出runtime路径]

默认源:  E:/rea-baiguiyexing/hyakki_auto/.venv/Lib/site-packages
默认目标: 本包目录下的 runtime/
base Python 来源: 当前运行此脚本的 Python 的根目录（须为 3.13 64-bit 独立发行）。
"""
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent.parent
DEFAULT_SRC = Path(r"E:\rea-baiguiyexing\hyakki_auto\.venv\Lib\site-packages")
DEFAULT_DST = HERE / "runtime"

# 砸豆运行必需的顶层依赖（排除 torch/ultralytics 等训练栈）
KEEP_DIRS = [
    "numpy", "numpy.libs", "cv2", "onnxruntime", "yaml", "_yaml", "PIL",
    "psutil", "win32", "win32comext", "win32com", "pythonwin",
    "pywin32_system32",
    "google", "flatbuffers", "onnx", "onnx.libs", "sympy", "mpmath",
    "filelock", "packaging", "ml_dtypes",
]
KEEP_FILES = ["pywin32.pth"]
KEEP_DISTINFO_PREFIX = (
    "numpy-", "opencv_python-", "onnxruntime-", "pyyaml-", "pillow-",
    "psutil-", "pywin32-", "onnx-", "flatbuffers-", "sympy-", "mpmath-",
    "filelock-", "packaging-", "ml_dtypes-", "protobuf-",
)


def mbsize(p):
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def main():
    src_sp = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_DST
    base = Path(sys.prefix)  # 运行本脚本的 Python 安装根

    if not src_sp.exists():
        print(f"[错误] 依赖源不存在: {src_sp}")
        sys.exit(1)
    if not (base / "python.exe").exists() or not (base / "Lib").exists():
        print(f"[错误] 当前 Python 不是独立发行（缺 python.exe/Lib）: {base}")
        sys.exit(1)

    if dst.exists():
        print(f"清理旧 runtime: {dst}")
        shutil.rmtree(dst)
    dst.mkdir(parents=True)

    # 1) base Python 运行时
    print(f"[1/3] 复制 Python 运行时 {base} ...")
    for item in base.iterdir():
        d = dst / item.name
        if item.is_dir():
            shutil.copytree(item, d)
        else:
            shutil.copy2(item, d)

    # 2) 精简依赖
    sp = dst / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    print(f"[2/3] 复制依赖 {src_sp} ...")
    n = 0
    for name in KEEP_DIRS:
        s = src_sp / name
        if s.exists():
            d = sp / name
            if s.is_dir():
                shutil.copytree(s, d)
            else:
                shutil.copy2(s, d)
            n += 1
        else:
            print(f"    ! 缺失 {name}")
    for name in KEEP_FILES:
        s = src_sp / name
        if s.exists():
            shutil.copy2(s, sp / name)
            n += 1
    for p in src_sp.iterdir():
        if (p.is_dir() and p.name.endswith(".dist-info")
                and p.name.startswith(KEEP_DISTINFO_PREFIX)):
            shutil.copytree(p, sp / p.name)
            n += 1
    print(f"    共复制 {n} 项")

    # 3) VC++ 运行库：onnxruntime/numpy 扩展依赖系统级 msvcp140，
    #    干净电脑未装 VC++ Redistributable 时会加载失败，故随包附带。
    system32 = Path(r"C:\Windows\System32")
    for dll in ("msvcp140.dll", "msvcp140_1.dll"):
        s = system32 / dll
        if s.exists():
            shutil.copy2(s, dst / dll)
            print(f"    + VC++ 运行库 {dll}")
        else:
            print(f"    ! 未找到 {s}")

    (dst / "RUNTIME_README.txt").write_text(
        "自包含 Python 运行时 + 砸豆必需依赖。由 tools/build_runtime.py 生成，勿手动改动。\n"
        f"Python {sys.version.split()[0]}\n", encoding="utf-8")
    print(f"[3/3] 完成，runtime 总大小 {mbsize(dst)/1024/1024:.1f} MB")


if __name__ == "__main__":
    main()
