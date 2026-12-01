# -*- coding: utf-8 -*-
"""
构建「空白子体模板 exe」：内置 child_app.py + core，题库为空，
运行时从 exe 尾部读取真实题库数据（tail_data.py）。
模板只 build 一次，之后母体生成子体=复制模板+追加数据，零外部依赖。
"""
import os, sys, subprocess, shutil, json

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
ASSETS = os.path.join(ROOT, "assets")
import time
TMP = os.path.join(ROOT, "_tmpl_build_" + str(int(time.time())))
ICON = os.path.join(ASSETS, "icon.ico")

# 准备构建目录：复制 child_app.py 和 core
os.makedirs(TMP, exist_ok=True)
shutil.copyfile(os.path.join(ROOT, "child_app.py"), os.path.join(TMP, "child_app.py"))
core_dst = os.path.join(TMP, "core")
shutil.copytree(os.path.join(ROOT, "core"), core_dst)
if os.path.exists(ICON):
    shutil.copyfile(ICON, os.path.join(TMP, "icon.ico"))

# 空题库占位（tail_data 模式下会被 exe 尾部数据覆盖）
empty = {"version": 3, "config": {"title": "模板"}, "questions": [],
         "secret": "template-secret", "private_key": "", "public_key": "", "answer_key": ""}
with open(os.path.join(TMP, "exam_data.json"), "w", encoding="utf-8") as f:
    json.dump(empty, f, ensure_ascii=False)

sep = ";" if os.name == "nt" else ":"
cmd = [PY, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
       "--name", "监考系统"]
if os.path.exists(os.path.join(TMP, "icon.ico")):
    cmd += ["--icon", os.path.join(TMP, "icon.ico")]
cmd += ["--add-data", "exam_data.json" + sep + "."]
if os.path.exists(os.path.join(TMP, "icon.ico")):
    cmd += ["--add-data", "icon.ico" + sep + "."]
cmd += ["--hidden-import", "core", "--hidden-import", "cryptography",
        "--hidden-import", "PIL", "--hidden-import", "requests", "child_app.py"]
cmd = [c for c in cmd if c]  # 去掉空串
print("BUILD TEMPLATE...")
r = subprocess.run(cmd, cwd=TMP, capture_output=True, text=True)
print("rc:", r.returncode)
if r.returncode != 0:
    print(r.stdout[-3000:]); print(r.stderr[-2000:]); sys.exit(1)

exe = os.path.join(TMP, "dist", "监考系统.exe")
out = os.path.join(ASSETS, "child_template.exe")
shutil.copyfile(exe, out)
print("TEMPLATE:", out, os.path.getsize(out), "bytes")
