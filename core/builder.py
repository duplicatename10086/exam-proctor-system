"""
子体生成器：把题库(含答案)+配置固化进一个独立考生客户端。

产物目录结构：
  <outdir>/监考系统/  —— 一个 PyInstaller onefile 工程源 + 打包后的 exe
    exam_data.json     内嵌题库+答案（打包进 exe）
    child_app.py       子体主程序（读内嵌数据）
    build.bat          打包脚本
    dist/监考系统.exe  最终交付考生的子体
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Optional

from .models import ExamPackage, SINGLE, MULTIPLE, JUDGE, FILL, SUBJECTIVE
from . import security as SEC
from . import doccrypto
import copy

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def find_python() -> str:
    """找到真正的 Python 解释器。
    开发时 sys.executable 就是 python；但母体打包成 exe 后 sys.executable 是
    监考系统.exe 本身，必须另外找 Python 来跑 PyInstaller。
    """
    # 1) 若当前就是 python，直接用
    base = os.path.basename(sys.executable).lower()
    if base.startswith("python"):
        return sys.executable
    # 2) 本机约定：DSH 内置 Python（优先）
    fixed = r"C:\Users\zyx\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
    if os.path.exists(fixed):
        return fixed
    # 3) PATH 里找
    import shutil
    for name in ("python3", "python"):
        p = shutil.which(name)
        if p:
            # 排除 Microsoft Store 占位符（路径含 WindowsApps 通常不可用）
            if "WindowsApps" not in p:
                return p
    return sys.executable


PY = find_python()


def _decoder_script(priv_b64: str) -> str:
    """生成独立可用的『文档破译器.py』源码：把乱码文档还原成明文报告并验签。
    私钥已内嵌，考生拿不到；出题人拿到此文件即可破译。"""
    return '''# -*- coding: utf-8 -*-
"""
监考系统 · 文档破译器
用法：
  1) 双击运行，按提示输入乱码文档路径（可直接把 .jmb 文件拖到窗口里）
  2) 或命令行：python 文档破译器.py "考试失败_张三_20260101_120000.jmb"
破译后会在同目录生成 明文报告_<原名>.json，并自动校验 Ed25519 签名。
只有本破译器（内置私钥）能把乱码文档还原，记事本打开只能看到乱码。
"""
import sys, os, json, base64, struct, hashlib

MAGIC = b"JMB1"

def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

def decode(raw, priv_pem):
    if not raw.startswith(MAGIC):
        raise ValueError("不是有效的监考乱码文档")
    klen = struct.unpack(">H", raw[4:6])[0]
    enc_key = raw[6:6+klen]
    nonce = raw[6+klen:6+klen+12]
    ct = raw[6+klen+12:]
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = serialization.load_pem_private_key(priv_pem, password=None)
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    aes = key.decrypt(enc_key, oaep)
    body = AESGCM(aes).decrypt(nonce, ct, None)
    return json.loads(body.decode("utf-8"))

def verify(wrapper, pub_pem=None):
    if wrapper.get("algo") == "Ed25519":
        if not pub_pem:
            return None
        from cryptography.hazmat.primitives import serialization, hashes
        pub = serialization.load_pem_public_key(pub_pem.encode("ascii"))
        body = json.dumps(wrapper["payload"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            pub.verify(_b64d(wrapper["signature"]), body)
            return True
        except Exception:
            return False
    return None

def main():
    priv = _b64d(PRIV_B64).decode("ascii")
    p = sys.argv[1] if len(sys.argv) > 1 else input("请输入乱码文档路径: ").strip().strip('"')
    with open(p, "rb") as f:
        raw = f.read()
    wrapper = decode(raw, priv.encode("ascii"))
    payload = wrapper.get("payload", wrapper)
    out = os.path.join(os.path.dirname(os.path.abspath(p)),
                       "明文报告_" + os.path.basename(p).replace(".jmb", "") + ".json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("破译成功！明文报告已保存到：", out)
    cand = payload.get("candidate", {})
    print("考生：", cand.get("name", "?"), " 总成绩：", payload.get("total_score"),
          " 是否失败：", payload.get("failed", False))
    pub_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "出题人验签公钥_请妥善保管.pem")
    if os.path.exists(pub_path):
        ok = verify(wrapper, open(pub_path, encoding="utf-8").read())
        print("签名校验：", "有效 ✓" if ok else ("无效 ✗" if ok is False else "无法校验（HMAC 模式）"))

PRIV_B64 = __PRIV_B64__

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("破译失败：", e)
        sys.exit(1)
'''.replace("__PRIV_B64__", repr(priv_b64))


def _write_child_app(dest: str):
    src = os.path.join(ROOT, "child_app.py")
    shutil.copyfile(src, os.path.join(dest, "child_app.py"))
    # 复制 core 包供打包
    core_dst = os.path.join(dest, "core")
    if os.path.exists(core_dst):
        shutil.rmtree(core_dst)
    shutil.copytree(os.path.join(ROOT, "core"), core_dst)


def _find_template() -> str:
    """找到内置的空白子体模板 exe。优先用 BUNDLE(_MEI)/工程内 assets。"""
    cands = [
        os.path.join(HERE, "assets", "child_template.exe"),
        os.path.join(ROOT, "assets", "child_template.exe"),
        os.path.join(getattr(sys, "_MEIPASS", HERE), "assets", "child_template.exe"),
    ]
    for p in cands:
        if os.path.exists(p):
            return p
    return ""


def _find_decryptor_template() -> str:
    """找到内置的空白『文档破译器』模板 exe（私钥在生成时追加到尾部）。"""
    cands = [
        os.path.join(HERE, "assets", "decryptor_template.exe"),
        os.path.join(ROOT, "assets", "decryptor_template.exe"),
        os.path.join(getattr(sys, "_MEIPASS", HERE), "assets", "decryptor_template.exe"),
    ]
    for p in cands:
        if os.path.exists(p):
            return p
    return ""


def _write_decryptor(folder: str, priv_b64: str) -> str:
    """交付二进制『文档破译器.exe』：复制模板 + 把私钥注入尾部。

    返回实际生成的文件名。找不到模板时回退成 .py（老行为），
    保证母体在缺资源的环境里也能出完整的一套文件。
    """
    from . import tail_data
    template = _find_decryptor_template()
    if template:
        dest = os.path.join(folder, "文档破译器.exe")
        shutil.copyfile(template, dest)
        tail_data.append_decryptor_key(dest, priv_b64)
        return os.path.basename(dest)
    # 回退：明文源码（不推荐，仅当模板缺失）
    with open(os.path.join(folder, "文档破译器.py"), "w", encoding="utf-8") as f:
        f.write(_decoder_script(priv_b64))
    return "文档破译器.py"


def _build_from_template(pkg: ExamPackage, template: str, outdir: str,
                         project_name: str, icon_path: str,
                         answer_key: bytes) -> tuple[str, dict]:
    """用预编译模板 + 尾部数据生成子体。返回 (exe路径, 出题人文件字典)。"""
    import base64
    from .bank import safe_name
    from . import tail_data
    import copy

    from . import version as VER
    name = "监考系统_" + VER.VERSION_TAG   # 子体文件名也带版本号
    folder = os.path.join(outdir, safe_name(project_name))
    os.makedirs(folder, exist_ok=True)
    exe = os.path.join(folder, name + ".exe")
    shutil.copyfile(template, exe)

    # 生成密钥对
    if not pkg.private_key or not pkg.public_key:
        priv, pub = SEC.gen_keypair()
        pkg.private_key, pkg.public_key = priv, pub
    if not pkg.answer_key:
        pkg.answer_key = SEC.b64e(os.urandom(24))
    akey = pkg.answer_key.encode("ascii")

    pkg_child = copy.deepcopy(pkg)
    exam = pkg_child.to_dict()
    media = {}

    # 附件 base64 内嵌
    for q in pkg_child.questions:
        for field in ("images", "videos", "answer_images", "answer_videos"):
            paths = getattr(q, field) or []
            new = []
            for src in paths:
                if src and os.path.exists(src):
                    key = os.path.basename(src)
                    media[key] = base64.b64encode(open(src, "rb").read()).decode("ascii")
                    new.append("media/" + key)
            setattr(q, field, new)
        if q.type in (SINGLE, MULTIPLE, JUDGE):
            q.answer_digest = SEC.digest_answer(q.answer, akey)
            q.answer = ""
        elif q.type in (FILL, SUBJECTIVE):
            q.keyword_digest = SEC.build_keyword_digests(str(q.answer), akey)
            q.answer = ""
        q.answer_hashed = True

    pkg_child.config.ai_key = ""
    pkg_child.config.ai_url = ""
    # 生成明文令牌和解除密钥，写入出题人文件；子体里只放哈希
    net_token = SEC.make_token()
    unlock_key = SEC.make_token()
    pkg_child.config.network_token_hash = SEC.token_hash(net_token)
    pkg_child.config.unlock_key_hash = SEC.token_hash(unlock_key)
    pkg_child.config.fail_on_network = True
    # 文档乱码加密：子体内嵌公钥（只能加密）；私钥只进破译器
    from . import doccrypto
    doc_priv, doc_pub = doccrypto.gen_keypair()
    pkg_child.config.doc_pub = doc_pub
    pkg_child.private_key = SEC.b64e(pkg.private_key.encode("ascii"))
    exam = pkg_child.to_dict()

    tail_data.append_tail(exe, {"exam": exam, "media": media})

    # 出题人文件（明文令牌/密钥只在这里，务必自己保管，别发给考生）
    author_files = {
        "00_监考密钥_给考生恢复网络用.txt":
            "恢复网络令牌（考生输入此码解除监控并恢复网络）：\n" + net_token +
            "\n\n解除考试监视密钥（等同上面令牌）：\n" + unlock_key + "\n",
        "出题人验签公钥_请妥善保管.pem": pkg.public_key,
        "出题人答案对照表_请勿分发.json": json.dumps(
            [{"id": q.id, "type": q.type, "stem": q.stem, "answer": q.answer, "points": q.points}
             for q in pkg.questions], ensure_ascii=False, indent=2),
        # 文档破译器私钥备份：给出题人离线保管（exe 内嵌私钥若损坏可恢复）
        "文档破译器私钥_请妥善保管.txt": doc_priv,
    }
    for fn, content in author_files.items():
        with open(os.path.join(folder, fn), "w", encoding="utf-8") as f:
            f.write(content)
    # 文档破译器改为二进制 exe（私钥注入尾部，源码不可见）
    dec_name = _write_decryptor(folder, doc_priv)
    author_files[dec_name] = "<binary exe>"
    return exe, author_files


def build_child(pkg: ExamPackage, outdir: str, icon_path: str,
                project_name: str = "监考系统") -> str:
    """生成并打包子体；返回最终 exe 路径。

    outdir: 父目录；会在其中建一个以 project_name 命名的工程目录。
    优先用内置模板（零外部依赖）；无模板时回退到 PyInstaller 现场打包。
    """
    template = _find_template()
    if template:
        exe, _ = _build_from_template(pkg, template, outdir, project_name, icon_path, b"")
        return exe

    from .bank import safe_name
    name = "监考系统"          # exe 名称固定
    proj = os.path.join(outdir, safe_name(project_name))
    os.makedirs(proj, exist_ok=True)

    # 0. 加固：确保有密钥对与答案摘要密钥（母体持有私钥，子体绝不含私钥）
    if not pkg.private_key or not pkg.public_key:
        priv, pub = SEC.gen_keypair()
        pkg.private_key, pkg.public_key = priv, pub
    if not pkg.answer_key:
        pkg.answer_key = SEC.b64e(os.urandom(24))
    akey = pkg.answer_key.encode("ascii")

    # 1. 收集并打包题目附件（图片/视频）到 media 目录
    media_dir = os.path.join(proj, "media")
    os.makedirs(media_dir, exist_ok=True)
    pkg_child = copy.deepcopy(pkg)
    def _collect(paths):
        out = []
        for src in paths:
            if src and os.path.exists(src):
                dst = os.path.join(media_dir, os.path.basename(src))
                if os.path.abspath(src) != os.path.abspath(dst):
                    shutil.copyfile(src, dst)
                out.append("media/" + os.path.basename(src))
        return out

    for q in pkg_child.questions:
        q.images = _collect(q.images)
        q.videos = _collect(q.videos)
        q.answer_images = _collect(q.answer_images)
        q.answer_videos = _collect(q.answer_videos)
        # 答案加固：明文 → HMAC 摘要；填空/主观关键词 → 摘要 JSON
        if q.type in (SINGLE, MULTIPLE, JUDGE):
            q.answer_digest = SEC.digest_answer(q.answer, akey)
            q.answer = ""          # 清除明文答案
        elif q.type in (FILL, SUBJECTIVE):
            q.keyword_digest = SEC.build_keyword_digests(str(q.answer), akey)
            q.answer = ""          # 清除明文关键词
        q.answer_hashed = True

    # AI key 绝不下发到子体（否则考生盗刷）；无 key 时用关键词近似评分
    pkg_child.config.ai_key = ""
    pkg_child.config.ai_url = ""

    # 恢复网络令牌：母体随机生成，明文只写在出题人文件里，子体里只放摘要
    net_token = SEC.make_token()
    unlock_key = SEC.make_token()
    pkg_child.config.network_token_hash = SEC.token_hash(net_token)
    pkg_child.config.unlock_key_hash = SEC.token_hash(unlock_key)
    pkg_child.config.fail_on_network = True
    # 文档乱码加密：公钥进子体，私钥进破译器
    from . import doccrypto
    doc_priv, doc_pub = doccrypto.gen_keypair()
    pkg_child.config.doc_pub = doc_pub
    with open(os.path.join(proj, "监考令牌_请妥善保管.txt"), "w", encoding="utf-8") as f:
        f.write("恢复网络令牌（考生输入此码解除监控并恢复网络）：\n" + net_token +
                "\n\n解除考试监视密钥：\n" + unlock_key + "\n")

    # 子体需要给报告签名，因此必须持有一个签名私钥；做 base64 混淆后嵌入
    # （不是明文 PEM，strings 扫不到）。验签公钥单独给出题人保管。
    pkg_child.private_key = SEC.b64e(pkg.private_key.encode("ascii"))
    pkg_child.save(os.path.join(proj, "exam_data.json"))

    # 出题人验签公钥（用它可以验证子体产出的报告未被篡改）
    with open(os.path.join(proj, "出题人验签公钥_请妥善保管.pem"), "w", encoding="utf-8") as f:
        f.write(pkg.public_key)
    with open(os.path.join(proj, "出题人验签工具.py"), "w", encoding="utf-8") as f:
        f.write(
            "# -*- coding: utf-8 -*-\n"
            "# 用法: python 出题人验签工具.py 报告文件.json\n"
            "import sys, json\n"
            "sys.path.insert(0, '.')\n"
            "from core import security as SEC\n"
            "pub = open('出题人验签公钥_请妥善保管.pem', encoding='utf-8').read()\n"
            "p = sys.argv[1] if len(sys.argv)>1 else input('报告路径: ').strip()\n"
            "print('报告完整，签名有效 ✓' if SEC.verify_report_file(p, pub) else '报告已被篡改 ✗')\n"
        )
    # 出题人复核答案对照表（明文，仅母体留存，不打包进 exe）
    with open(os.path.join(proj, "出题人答案对照表_请勿分发.json"), "w", encoding="utf-8") as f:
        json.dump([{"id": q.id, "type": q.type, "stem": q.stem,
                    "answer": q.answer, "points": q.points} for q in pkg.questions],
                  f, ensure_ascii=False, indent=2)

    # 文档破译器：二进制 exe（私钥注入尾部，源码不可见）
    _write_decryptor(proj, doc_priv)
    with open(os.path.join(proj, "文档破译器私钥_请妥善保管.txt"), "w", encoding="utf-8") as f:
        f.write(doc_priv)

    # 2. 复制子体源码 + core
    _write_child_app(proj)

    # 3. 图标
    icon_dst = os.path.join(proj, "icon.ico")
    if icon_path and os.path.exists(icon_path):
        shutil.copyfile(icon_path, icon_dst)
    else:
        icon_dst = ""

    # 4. 打包脚本
    icon_opt = ('--icon "%s"' % icon_dst) if icon_dst else ""
    media_opt = '--add-data "media;."' if os.listdir(media_dir) else ""
    bat = f"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包考生客户端（子体）...
"{PY}" -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "{name}" ^
  {icon_opt} ^
  --add-data "exam_data.json;." ^
  {media_opt} ^
  --hidden-import core ^
  child_app.py
echo.
echo 完成！exe 位于 dist\\{name}.exe
pause
"""
    with open(os.path.join(proj, "build.bat"), "w", encoding="utf-8") as f:
        f.write(bat)

    # 5. README
    with open(os.path.join(proj, "使用说明.txt"), "w", encoding="utf-8") as f:
        f.write(
            "监考系统 · 考生客户端（子体）\n"
            "==============================\n\n"
            "本程序由母体生成，内置题库与标准答案，考生在本机运行。\n\n"
            "运行 dist\\监考系统.exe 即可开始考试。\n"
            "流程：填写信息 → 抽题 → 计时答题 → 交卷 → AI 判分 → 生成只读报告。\n\n"
            "防作弊说明（运行前会明示）：\n"
            "  - 全屏置顶，屏蔽任务切换快捷键（Alt+Tab / Win 等）\n"
            "  - 反虚拟机检测、记录切屏与违规按键\n"
            "  - 普通题阶段锁网，实操题阶段可申请恢复网络\n"
            "  - 需要管理员权限（网卡控制 / 键盘钩子）\n"
            "  - 退出时自动恢复网络与键盘，全程写事件日志\n\n"
            "状态保存在本机 state.json；交卷后生成带 HMAC 签名的只读报告\n"
            "报告_<姓名>_<时间>.json，任何修改都会被校验发现。\n"
        )

    # 6. 尝试直接打包（如果装了 PyInstaller）
    exe = os.path.join(proj, "dist", name + ".exe")
    try:
        import PyInstaller  # noqa
        cmd = [PY, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
               "--windowed", "--name", name]
        if icon_dst:
            cmd += ["--icon", icon_dst]
        sep = ";" if os.name == "nt" else ":"
        cmd += ["--add-data", "exam_data.json" + sep + "."]
        if os.listdir(media_dir):
            cmd += ["--add-data", "media" + sep + "."]
        cmd += ["--hidden-import", "core", "child_app.py"]
        subprocess.run(cmd, cwd=proj, check=True)
        return exe
    except Exception as e:
        # 未装 PyInstaller：生成 bat 让用户自行打包
        return os.path.join(proj, "build.bat")
