# -*- coding: utf-8 -*-
"""
构建「空白文档破译器模板 exe」：内置 decryptor_app.py + cryptography，
不含任何私钥。母体生成子体时复制本模板并把私钥追加到 exe 尾部，
因此交付的是二进制 exe，看不到 Python 源码、也看不到私钥明文。

模板只 build 一次，之后母体生成破译器 = 复制模板 + 追加私钥，零外部依赖。
"""
import os
import sys
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
ASSETS = os.path.join(ROOT, "assets")

cmd = [PY, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
       "--name", "文档破译器",
       "--hidden-import", "cryptography",
       "--hidden-import", "cryptography.hazmat.primitives.asymmetric.rsa",
       "--collect-all", "cryptography",
       os.path.join(ROOT, "decryptor_app.py")]
print("BUILD DECRYPTOR TEMPLATE:", " ".join(cmd))
r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
if r.returncode != 0:
    print(r.stdout[-3000:])
    print(r.stderr[-2000:])
    sys.exit(1)

exe = os.path.join(ROOT, "dist", "文档破译器.exe")
out = os.path.join(ASSETS, "decryptor_template.exe")
os.makedirs(ASSETS, exist_ok=True)
import shutil
shutil.copyfile(exe, out)
print("TEMPLATE:", out, os.path.getsize(out), "bytes")
