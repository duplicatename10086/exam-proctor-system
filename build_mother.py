# -*- coding: utf-8 -*-
"""打包母体 exe 并复制到桌面。"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
ICON = os.path.join(ROOT, "assets", "icon.ico")
sys.path.insert(0, ROOT)
from core import version as VER

# 文件名带版本号（与窗口标题、报告版本一致）
EXE_NAME = "监考系统_" + VER.VERSION_TAG

cmd = [
    PY, "-m", "PyInstaller",
    "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", EXE_NAME,
    "--icon", ICON,
    "--add-data", os.path.join("bank.json") + ";" + ".",
    "--add-data", os.path.join("assets", "icon.ico") + ";assets",
    # 生成子体需要的源码：exe 运行时 __file__ 指向 _MEI 临时目录，
    # 必须把子体源码和 core 包作为数据文件一起打包，否则 build_child 找不到
    "--add-data", "child_app.py" + ";.",
    "--add-data", "core" + ";core",
    # 内置空白子体模板：生成子体=复制模板+尾部追加数据，零外部 Python 依赖
    "--add-data", os.path.join("assets", "child_template.exe") + ";assets",
    # 内置空白文档破译器模板：生成时复制模板+尾部注入私钥，交付二进制 exe
    "--add-data", os.path.join("assets", "decryptor_template.exe") + ";assets",
    "--hidden-import", "core",
    "author_app.py",
]
print("RUN:", " ".join(cmd))
r = subprocess.run(cmd, cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
print(r.stdout[-4000:])
print("returncode:", r.returncode)

exe = os.path.join(ROOT, "dist", EXE_NAME + ".exe")
if os.path.exists(exe):
    desktop = os.path.join(os.path.expanduser("~"), "Desktop", EXE_NAME + ".exe")
    shutil.copyfile(exe, desktop)
    print("COPIED TO:", desktop, os.path.getsize(desktop), "bytes")
    # 同时更新无版本号的名字，兼容旧的快捷方式/引用
    legacy = os.path.join(os.path.expanduser("~"), "Desktop", "监考系统.exe")
    try:
        shutil.copyfile(exe, legacy)
        print("COPIED TO (legacy):", legacy)
    except Exception as e:
        print("legacy copy skipped:", e)
else:
    print("EXE NOT FOUND")
