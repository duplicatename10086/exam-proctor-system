# -*- coding: utf-8 -*-
"""
监考系统 —— 子体（考生用）
母体生成的内置题库客户端。流程：信息→抽题→计时→交卷→AI判分→只读报告。
"""
from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

HERE = os.path.dirname(os.path.abspath(__file__))
# PyInstaller onefile 解压目录
BUNDLE = getattr(sys, "_MEIPASS", HERE)
sys.path.insert(0, BUNDLE)
sys.path.insert(0, HERE)

from core.models import (ExamPackage, ExamConfig, ExamState, Question, QTYPES,
                         QTYPE_LABELS, SINGLE, MULTIPLE, JUDGE, FILL, SUBJECTIVE)
from core.storage import StateStore, build_report, write_report, verify_report
from core.grader import grade_all
from core import anticheat
from core import ui_theme as TH
from core import security as SEC
from core import tail_data
from core import doccrypto
from core import version as VER

# 数据目录：优先用临时目录（尾部数据模式），否则用打包目录
# 注意：一定要保证父目录存在且可写，否则 PyInstaller 里 os.makedirs 会抛
# "Failed to create parent directory structure." 导致整个程序起不来。
def _pick_runtime_dir():
    import tempfile
    cands = [
        os.path.join(os.environ.get("TEMP") or "", "_proctor_child_data"),
        os.path.join(tempfile.gettempdir(), "_proctor_child_data"),
        os.path.join(os.path.expanduser("~"), "_proctor_child_data"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "_proctor_child_data"),
    ]
    for c in cands:
        if not c or not c.strip(os.sep):
            continue
        try:
            os.makedirs(c, exist_ok=True)
            probe = os.path.join(c, ".wtest")
            with open(probe, "w") as f:
                f.write("1")
            os.remove(probe)
            return c
        except Exception:
            continue
    return cands[-1]

_RUNTIME_DIR = _pick_runtime_dir()
DATA_FILE = os.path.join(BUNDLE, "exam_data.json")
if not os.path.exists(DATA_FILE):
    DATA_FILE = os.path.join(HERE, "exam_data.json")


def _install_tail_data():
    """若 exe 尾部带有题库数据，解压到临时目录并返回数据文件路径。
    这样子体exe自包含（题目+答案+附件都在 exe 里），拷走单个 exe 即可用。"""
    blob = tail_data.read_tail()
    if not blob:
        return None
    import base64
    os.makedirs(_RUNTIME_DIR, exist_ok=True)
    exam = blob.get("exam")
    media = blob.get("media", {})
    if not exam:
        return None
    # 写附件
    mdir = os.path.join(_RUNTIME_DIR, "media")
    os.makedirs(mdir, exist_ok=True)
    for name, b64 in media.items():
        try:
            with open(os.path.join(mdir, os.path.basename(name)), "wb") as f:
                f.write(base64.b64decode(b64))
        except Exception:
            pass
    # 写题库 json
    path = os.path.join(_RUNTIME_DIR, "exam_data.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(exam, f, ensure_ascii=False)
    return path


try:
    _TAIL_DATA_FILE = _install_tail_data()
except Exception as _e:
    _TAIL_DATA_FILE = None
    try:
        with open(os.path.join(os.environ.get("TEMP", "."), "child_startup_err.txt"), "w", encoding="utf-8") as _f:
            _f.write("install_tail_data failed: " + repr(_e))
    except Exception:
        pass
if _TAIL_DATA_FILE:
    DATA_FILE = _TAIL_DATA_FILE

STATE_FILE = os.path.join(os.path.expanduser("~"), "监考系统_state.json")
ICON = os.path.join(BUNDLE, "icon.ico")
WHITE_C = "#FFFFFF"


def storage_sign_fallback(report: dict, secret: str) -> dict:
    """无 Ed25519 私钥时的 HMAC 签名兜底（保持报告结构一致）。"""
    import base64, hashlib, hmac
    body = SEC.canonical_json(report)
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode("ascii").rstrip("=")
    return {"payload": report, "signature": sig, "algo": "HMAC-SHA256",
            "sha256": hashlib.sha256(body).hexdigest()}


class ExamApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(VER.full_title("子体（考生）"))
        self.root.geometry("1024x740")
        TH.setup(self.root)
        if os.path.exists(ICON):
            try:
                self.root.iconbitmap(ICON)
            except Exception:
                pass
        self.pkg = ExamPackage.load(DATA_FILE)
        # 题目附件相对路径 → 打包目录绝对路径
        for q in self.pkg.questions:
            q.images = [self._media_abs(p) for p in q.images]
            q.videos = [self._media_abs(p) for p in q.videos]
            q.answer_images = [self._media_abs(p) for p in q.answer_images]
            q.answer_videos = [self._media_abs(p) for p in q.answer_videos]
        self.cfg: ExamConfig = self.pkg.config
        # 加固：报告签名私钥（base64 混淆）、答案摘要密钥、验签公钥
        self.priv_pem = ""
        if self.pkg.private_key:
            try:
                self.priv_pem = SEC.b64d(self.pkg.private_key).decode("ascii")
            except Exception:
                self.priv_pem = self.pkg.private_key
        self.answer_key = self.pkg.answer_key
        self.verify_pub = self.pkg.public_key
        self.clock = SEC.MonotonicClock()
        self.store = StateStore(STATE_FILE, pub_pem=self.answer_key or "proctor")
        self.state = self.store.load() or ExamState()
        self.state.candidate["_exam_title"] = self.cfg.title
        self.state.candidate["_pass_score"] = self.cfg.pass_score
        anticheat.set_log_callback(self._ac_event)

        self.net = anticheat.NetworkLock(enabled=self.cfg.ac_network_lock)
        self.kbd = anticheat.KeyboardGuard(enabled=self.cfg.ac_block_keys)
        self.kbd.set_violation_callback(lambda v: self._ac_event("key_violation", v))
        # 本地 AI 服务监测（防用惊云/Ollama 等本地模型查答案）
        self.ai_watcher = anticheat.LocalAIWatcher(on_detect=self._on_local_ai)
        self.local_ai_signs = []   # 本次考试检测到的 AI 服务迹象
        self.unlocked = bool(self.state.candidate.get("_unlocked", False))  # 是否已用监考密钥合法解除监视
        self._net_violations = 0   # 未经授权恢复网络的检测次数
        self._failed = False
        self._tick_count = 0
        self._net_check_busy = False   # 网络检测后台任务互斥锁，避免任务堆积
        self._ai_check_busy = False
        self.vm = {"suspected": False, "signs": [], "hardware": ""}
        self._tick_id = None
        self._answers_vars = {}
        self._qwidget = None
        self._restore_state()

        self._build_intro()

    def _media_abs(self, p):
        if not p:
            return p
        if os.path.isabs(p):
            return p
        cand = os.path.join(BUNDLE, p.replace("/", os.sep))
        if os.path.exists(cand):
            return cand
        cand3 = os.path.join(_RUNTIME_DIR, p.replace("/", os.sep))
        if os.path.exists(cand3):
            return cand3
        cand2 = os.path.join(HERE, p.replace("/", os.sep))
        return cand2 if os.path.exists(cand2) else cand

    # ---------- 后台任务调度 ----------
    def _bg(self, fn, on_done=None, on_error=None):
        """耗时操作放后台线程；结果通过 root.after 切回主线程处理。

        Tkinter 不是线程安全的：任何控件/弹窗操作都必须在主线程做。
        这个函数保证 fn() 在后台跑，on_done/on_error 在主线程跑。
        """
        def worker():
            err = False
            try:
                result = fn()
            except Exception as e:
                result = e
                err = True
            if on_done is not None or on_error is not None:
                def back():
                    if err:
                        if on_error is not None:
                            on_error(result)
                    elif on_done is not None:
                        on_done(result)
                try:
                    self.root.after(0, back)
                except Exception:
                    pass
        threading.Thread(target=worker, daemon=True).start()

    # ---------- 反作弊事件回调 ----------
    def _ac_event(self, kind, detail=""):
        self.state.event(kind, detail)

    def _on_local_ai(self, info: dict):
        """检测到本地 AI 服务：记录 + 醒目告警。

        本回调在 watcher 后台线程执行，弹窗/存盘必须切回主线程，
        否则会与 Tk 事件循环争抢资源导致整个界面卡死。
        """
        signs = list(info.get("signs", []))
        if not signs:
            return
        def back():
            for s in signs:
                if s not in self.local_ai_signs:
                    self.local_ai_signs.append(s)
                    self.state.event("local_ai_detected", s)
            try:
                self._save()
                messagebox.showwarning(
                    "反作弊警告",
                    "检测到本机正在运行本地 AI 模型服务（如惊云/Ollama/LM Studio）。\n"
                    "考试期间使用 AI 辅助作答属于违规行为，已记入报告：\n\n"
                    + "\n".join("• " + s for s in signs))
            except Exception:
                pass
        try:
            self.root.after(0, back)
        except Exception:
            pass

    def _upload_answer_media(self, qid=None):
        """考生为当前题上传作答附件（图片/视频），按题存储，附进报告。"""
        from tkinter import filedialog
        if qid is None:
            qid = self._questions[self._cur_idx].id
        paths = filedialog.askopenfilenames(
            title="选择本题作答附件（可多选）",
            filetypes=[("图片/视频", "*.png *.jpg *.jpeg *.gif *.bmp *.webp *.mp4 *.avi *.mov *.mkv *.webm")])
        if not paths:
            return
        mapping = dict(self.state.candidate.get("_answer_media", {}))
        cur = list(mapping.get(qid, []))
        cur.extend(paths)
        mapping[qid] = cur
        self.state.candidate["_answer_media"] = mapping
        self._save()
        self._refresh_upload_lbl()
        messagebox.showinfo("提示", "已为本题上传 %d 个作答附件。" % len(paths))

    def _refresh_upload_lbl(self):
        if not hasattr(self, "upload_lbl"):
            return
        qid = self._questions[self._cur_idx].id
        n = len(dict(self.state.candidate.get("_answer_media", {})).get(qid, []))
        self.upload_lbl.configure(text=("本题已上传 %d 个附件" % n) if n else "本题暂无作答附件")

    # ---------- 状态清理：退出即失败，不再支持断点续考 ----------
    def _restore_state(self):
        # 上次若是非正常退出遗留的 running 状态，直接丢弃：
        # 上次退出时已经判失败并生成了失败报告，这里不再允许恢复。
        self.resume = False
        if self.state.status == "running":
            self.store.clear()
            self.state = ExamState()
            self.state.candidate["_exam_title"] = self.cfg.title
            self.state.candidate["_pass_score"] = self.cfg.pass_score

    # ---------- 界面：欢迎/信息采集 ----------
    def _build_intro(self):
        self._clear()
        # 顶部蓝色标题条
        TH.header(self.root, "监考系统", "考生客户端 · 请如实填写信息后开始")
        # 页面容器
        page = ttk.Frame(self.root, style="BG.TFrame", padding=20)
        page.pack(fill="both", expand=True)

        hero = TH.card(page, padding=18)
        hero.pack(fill="x")
        ttk.Label(hero, text=self.cfg.title, style="Stem.TLabel",
                  font=(TH.FONT, 18, "bold")).pack(anchor="w")
        ttk.Label(hero, text="时长 %d 分钟   •   及格 %g 分   •   共 %d 题" % (
            self.cfg.duration_minutes, self.cfg.pass_score,
            sum(self.cfg.counts.values())), style="Sub.TLabel").pack(anchor="w", pady=(4, 0))

        info = ttk.LabelFrame(page, text="考生信息", style="Card.TLabelframe", padding=14)
        info.pack(fill="x", pady=(14, 8))
        self.fields = {}
        for i, (k, label) in enumerate([("name", "姓名"), ("id", "学号 / 工号"), ("class", "班级 / 部门")]):
            ttk.Label(info, text=label, style="Card.TLabel").grid(row=i, column=0, sticky="e", padx=10, pady=7)
            e = ttk.Entry(info, width=34, style="Card.TEntry")
            e.grid(row=i, column=1, sticky="w", pady=7)
            if self.state.candidate.get(k):
                e.insert(0, self.state.candidate[k])
            self.fields[k] = e

        guards = [
            ("全屏锁定 + 隐藏任务栏", self.cfg.ac_fullscreen),
            ("键盘钩子屏蔽切换快捷键", self.cfg.ac_block_keys),
            ("反虚拟机检测", self.cfg.ac_anti_vm),
            ("普通题阶段锁定网络", self.cfg.ac_network_lock),
            ("申请管理员权限", self.cfg.ac_uac),
        ]
        gf = ttk.LabelFrame(page, text="防护声明", style="Card.TLabelframe", padding=12)
        gf.pack(fill="x", pady=6)
        ttk.Label(gf, text="本场考试将启用以下防护，退出时自动恢复；考试全程记录。",
                  style="Sub.TLabel").pack(anchor="w", pady=(0, 6))
        for name, on in guards:
            ttk.Label(gf, text=("  ✓  " if on else "  ×  ") + name,
                      style="OK.TLabel" if on else "Sub.TLabel").pack(anchor="w", pady=1)

        btns = ttk.Frame(page, style="BG.TFrame")
        btns.pack(fill="x", pady=(16, 0))
        self._intro_btns = btns
        ttk.Button(btns, text="同意并开始考试", style="Primary.TButton",
                   command=self._start_exam).pack(side="left")
        ttk.Button(btns, text="更新准备", style="Ghost.TButton",
                   command=self._prepare_update).pack(side="left", padx=8)
        # 注意：已取消「恢复未完成考试」——中途退出一律判为考试失败，
        # 并自动生成失败报告，不存在可恢复的未交卷状态。

    # ---------- 开始考试 ----------
    def _start_exam(self):
        for k, e in self.fields.items():
            self.state.candidate[k] = e.get().strip()
        if not self.state.candidate.get("name"):
            messagebox.showwarning("提示", "请填写姓名"); return

        # UAC 提权
        if self.cfg.ac_uac and not anticheat.is_admin():
            if not anticheat.ensure_admin():
                messagebox.showwarning("提示", "未获得管理员权限，部分防护将不可用。")

        # 明示防护已启用
        anticheat.protect_process()

        # 全屏 + 键盘钩子（即时操作，留在主线程）
        if self.cfg.ac_fullscreen:
            anticheat.make_fullscreen(self.root)
        if self.cfg.ac_block_keys:
            if not self.kbd.hook():
                messagebox.showwarning("提示", "键盘钩子安装失败（可能权限不足）。")

        # 开局的三项检测（虚拟机 / 断网 / AI 服务）都要跑 PowerShell 或
        # netstat，加起来可能 4~6 秒。放后台线程做，界面先出"正在准备"提示，
        # 完成后再切回主线程抽题、进考试界面——避免点开始后整窗冻结。
        self._set_start_busy(True)
        def prepare():
            vm = (anticheat.detect_vm() if self.cfg.ac_anti_vm
                  else {"suspected": False, "signs": [], "hardware": ""})
            net_ok = self.net.disable() if self.cfg.ac_network_lock else False
            ai = anticheat.detect_local_ai()
            return vm, net_ok, ai

        def prepared(result):
            vm, net_ok, ai = result
            self._set_start_busy(False)
            self.vm = vm
            self.state.event("anti_vm", "虚拟机嫌疑=%s 迹象=%s" % (
                vm.get("suspected"), vm.get("signs")))
            if self.cfg.ac_network_lock:
                self.state.event("network_lock", "普通题阶段网络已锁定=%s" % net_ok)

            # AI 服务监测（后台周期检测）立即启动，开局结果并入
            self.ai_watcher.start()
            try:
                if ai.get("suspected"):
                    for s in ai["signs"]:
                        if s not in self.local_ai_signs:
                            self.local_ai_signs.append(s)
                            self.state.event("local_ai_detected", s)
                    messagebox.showwarning("反作弊提醒",
                        "开局检测到本机正在运行本地 AI 模型服务，本次考试将被标记：\n\n"
                        + "\n".join("• " + s for s in ai["signs"]))
                if vm.get("suspected"):
                    messagebox.showwarning("反作弊提醒", "检测到虚拟机环境，本次考试将被标记。")
            except Exception:
                pass

            # 抽题 + 进入考试界面
            self._draw_questions()
            self.state.status = "running"
            self.state.start_ts = self.clock.now()
            self.state.start_wall = time.time()
            self.state.answers = {}
            self._save()
            self._build_exam_ui()

        def prepare_failed(err):
            self._set_start_busy(False)
            messagebox.showerror("启动失败", "考试初始化失败：%s" % err)

        self._bg(prepare, prepared, prepare_failed)

    def _set_start_busy(self, busy: bool):
        """开局准备期间禁用按钮并显示提示，避免重复点击/看似卡死。"""
        try:
            if not hasattr(self, "_intro_btns"):
                return
            state = "disabled" if busy else "normal"
            for w in self._intro_btns.winfo_children():
                if isinstance(w, (tk.Button, ttk.Button)):
                    w.configure(state=state)
            if busy:
                if not hasattr(self, "_prep_lbl"):
                    self._prep_lbl = ttk.Label(self._intro_btns, text="正在准备考试，请稍候…",
                                               style="Sub.TLabel")
                self._prep_lbl.pack(side="left", padx=8)
            elif hasattr(self, "_prep_lbl"):
                self._prep_lbl.pack_forget()
            self.root.update_idletasks()
        except Exception:
            pass

    # ---------- 抽题 ----------
    def _draw_questions(self):
        picked = []
        rng = random.Random()
        for t in QTYPES:
            pool = [q for q in self.pkg.questions if q.type == t]
            n = min(self.cfg.counts.get(t, 0), len(pool))
            if n > 0:
                picked += rng.sample(pool, n)
        if self.cfg.shuffle_questions:
            rng.shuffle(picked)
        self._questions = picked
        self.state.question_ids = [q.id for q in picked]
        for q in picked:
            q.points = self.cfg.points.get(q.type, q.points)
        self._qmap = {q.id: q for q in picked}

    # ---------- 考试界面 ----------
    def _build_exam_ui(self):
        self._clear()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # 顶部蓝色条：标题 + 计时 + 进度
        top = ttk.Frame(self.root, style="Header.TFrame", height=64)
        top.pack(fill="x", side="top")
        top.pack_propagate(False)
        ttk.Label(top, text=self.cfg.title, style="Title.TLabel").pack(side="left", padx=20)
        self.time_var = tk.StringVar()
        self.time_lbl = tk.Label(top, textvariable=self.time_var, font=("Consolas", 18, "bold"),
                                 fg=WHITE_C, bg=TH.PRIMARY_DK, padx=12, pady=4, relief="flat")
        self.time_lbl.pack(side="right", padx=16, pady=10)
        self.progress_var = tk.StringVar()
        tk.Label(top, textvariable=self.progress_var, font=(TH.FONT, 11),
                 fg="#DBEAFE", bg=TH.PRIMARY).pack(side="right", padx=8)

        body = ttk.Frame(self.root, style="BG.TFrame")
        body.pack(fill="both", expand=True, padx=12, pady=10)

        # 左侧答题卡（白卡片）
        left = TH.card(body, padding=10)
        left.pack(side="left", fill="y")
        ttk.Label(left, text="答题卡", style="Card.TLabel",
                  font=(TH.FONT, 12, "bold")).pack(anchor="w", pady=(0, 8))
        self.nav = ttk.Frame(left, style="Card.TFrame")
        self.nav.pack(fill="y")
        self.nav_btns = []
        for i, q in enumerate(self._questions):
            b = tk.Button(self.nav, text=str(i+1), width=3,
                          font=(TH.FONT, 10, "bold"), relief="flat",
                          bg=TH.NAV_BG, fg=TH.TEXT,
                          activebackground=TH.NAV_DONE,
                          command=lambda qq=q: self._show_question(qq))
            b.grid(row=i//5, column=i%5, padx=3, pady=3)
            self.nav_btns.append(b)
        # 图例
        legend = ttk.Frame(left, style="Card.TFrame")
        legend.pack(side="bottom", pady=(10, 0))
        tk.Label(legend, text="■ 当前", fg=TH.NAV_CUR, bg=TH.WHITE, font=(TH.FONT, 8)).pack(anchor="w")
        tk.Label(legend, text="■ 已答", fg=TH.PRIMARY, bg=TH.WHITE, font=(TH.FONT, 8)).pack(anchor="w")
        tk.Label(legend, text="■ 未答", fg=TH.TEXT_SUB, bg=TH.WHITE, font=(TH.FONT, 8)).pack(anchor="w")

        # 右侧题目区（白卡片）
        right = TH.card(body, padding=0)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        self.q_frame = ttk.Frame(right, style="Card.TFrame")
        self.q_frame.pack(fill="both", expand=True, padx=18, pady=16)

        # 底部按钮栏
        btnbar = ttk.Frame(right, style="Card.TFrame")
        btnbar.pack(fill="x", padx=18, pady=(0, 14))
        ttk.Button(btnbar, text="◀ 上一题", style="Ghost.TButton",
                   command=self._prev_q).pack(side="left")
        ttk.Button(btnbar, text="下一题 ▶", style="Primary.TButton",
                   command=self._next_q).pack(side="left", padx=8)
        ttk.Button(btnbar, text="上传本题作答附件", style="Ghost.TButton",
                   command=self._upload_answer_media).pack(side="left", padx=8)
        self.upload_lbl = ttk.Label(btnbar, text="", style="Sub.TLabel")
        self.upload_lbl.pack(side="left", padx=4)
        if self.cfg.ac_network_lock:
            btn_text = "监视已解除" if getattr(self, "unlocked", False) else "解除考试监视（输入密钥）"
            self.net_btn = ttk.Button(btnbar, text=btn_text,
                                      style="Ghost.TButton", command=self._request_network)
            self.net_btn.pack(side="left", padx=8)
        ttk.Button(btnbar, text="交卷", style="Danger.TButton",
                   command=self._submit).pack(side="right")

        self._cur_idx = 0
        if self._questions:
            self._show_question(self._questions[0])
        self._tick()

    def _show_question(self, q):
        self._cur_idx = self._questions.index(q)
        for w in self.q_frame.winfo_children():
            w.destroy()
        self._answers_vars = {}

        # 题型徽章 + 题号
        badge = tk.Frame(self.q_frame, bg=TH.PRIMARY_LT)
        badge.pack(anchor="w", pady=(0, 8))
        tk.Label(badge, text="  " + QTYPE_LABELS[q.type] + "  ",
                 font=(TH.FONT, 10, "bold"), fg=TH.PRIMARY_DK, bg=TH.PRIMARY_LT,
                 padx=4, pady=3).pack(side="left")
        tk.Label(self.q_frame, text="第 %d / %d 题" % (self._cur_idx+1, len(self._questions)),
                 font=(TH.FONT, 10), fg=TH.TEXT_SUB, bg=TH.WHITE).pack(side="top", anchor="w")
        tk.Label(self.q_frame, text="（%g 分）" % q.points,
                 font=(TH.FONT, 10), fg=TH.PRIMARY, bg=TH.WHITE).pack(anchor="w", pady=(2, 4))

        # 题干卡片
        stem_card = tk.Frame(self.q_frame, bg=TH.BG_SOFT, padx=12, pady=10)
        stem_card.pack(fill="x", pady=(0, 12))
        tk.Label(stem_card, text=q.stem, wraplength=640, justify="left",
                 font=(TH.FONT, 12), fg=TH.TEXT, bg=TH.BG_SOFT).pack(anchor="w")

        # 题目附件（图片/视频）
        media = [p for p in (list(q.images) + list(q.videos)) if p and os.path.exists(p)]
        if media:
            mcard = tk.Frame(self.q_frame, bg=TH.WHITE, padx=10, pady=6)
            mcard.pack(fill="x", pady=(0, 10))
            ttk.Label(mcard, text="题目附件：", style="Sub.TLabel").pack(anchor="w")
            for p in media:
                is_img = p.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"))
                if is_img:
                    try:
                        from PIL import Image, ImageTk
                        im = Image.open(p); im.thumbnail((320, 240))
                        photo = ImageTk.PhotoImage(im)
                        lbl = tk.Label(mcard, image=photo, bg=TH.WHITE, cursor="hand2")
                        lbl.image = photo  # 保持引用
                        lbl.pack(anchor="w", pady=3)
                    except Exception:
                        tk.Label(mcard, text="[图片] " + os.path.basename(p),
                                 fg=TH.PRIMARY, bg=TH.WHITE).pack(anchor="w")
                else:
                    def _openvideo(path=p):
                        try:
                            os.startfile(path)
                        except Exception:
                            pass
                    tk.Button(mcard, text="▶ 播放 " + os.path.basename(p),
                              fg=TH.PRIMARY, bg=TH.BG_SOFT, relief="flat",
                              font=(TH.FONT, 9), command=_openvideo).pack(anchor="w", pady=3)

        opts = list(q.options)
        if self.cfg.shuffle_options and q.type in (SINGLE, MULTIPLE):
            # 保留 A/B/C/D 标签，只打乱内容
            import string
            labels = [string.ascii_uppercase[i] for i in range(len(opts))]
            pairs = list(zip(labels, opts))
            random.shuffle(pairs)
            opts = ["%s. %s" % (l, o.split(".", 1)[-1].strip() if "." in o else o) for l, o in pairs]

        cur = self.state.answers.get(q.id)
        if q.type in (SINGLE, JUDGE):
            v = tk.StringVar(value=str(cur) if cur else "")
            self._answers_vars[q.id] = v
            for o in opts:
                key = o.split(".", 1)[0].strip().upper()
                tk.Radiobutton(self.q_frame, text=o, variable=v, value=key,
                               font=(TH.FONT, 11), fg=TH.TEXT, bg=TH.WHITE,
                               selectcolor=TH.PRIMARY_LT, activebackground=TH.WHITE,
                               anchor="w", command=lambda: (self._save_answer(q), self._refresh_nav())).pack(
                                   fill="x", anchor="w", padx=16, pady=3)
        elif q.type == MULTIPLE:
            cur_list = cur if isinstance(cur, list) else []
            vars_ = {}
            for o in opts:
                key = o.split(".", 1)[0].strip().upper()
                vv = tk.BooleanVar(value=key in cur_list)
                vars_[key] = vv
                tk.Checkbutton(self.q_frame, text=o, variable=vv,
                               font=(TH.FONT, 11), fg=TH.TEXT, bg=TH.WHITE,
                               selectcolor=TH.PRIMARY_LT, activebackground=TH.WHITE,
                               anchor="w", command=lambda: (self._save_answer(q), self._refresh_nav())).pack(
                                   fill="x", anchor="w", padx=16, pady=3)
            self._answers_vars[q.id] = vars_
        elif q.type == FILL:
            t = tk.Text(self.q_frame, height=3, wrap="word", font=(TH.FONT, 11),
                        fg=TH.TEXT, bg=TH.WHITE, relief="solid", bd=1,
                        highlightbackground=TH.BORDER, highlightcolor=TH.PRIMARY,
                        highlightthickness=1, padx=8, pady=6)
            t.pack(fill="x", padx=16, pady=6)
            if cur:
                t.insert("1.0", str(cur))
            t.bind("<KeyRelease>", lambda e: (self._save_answer(q), self._refresh_nav()))
            self._answers_vars[q.id] = t
        elif q.type == SUBJECTIVE:
            t = tk.Text(self.q_frame, height=9, wrap="word", font=(TH.FONT, 11),
                        fg=TH.TEXT, bg=TH.WHITE, relief="solid", bd=1,
                        highlightbackground=TH.BORDER, highlightcolor=TH.PRIMARY,
                        highlightthickness=1, padx=10, pady=8)
            t.pack(fill="both", expand=True, padx=16, pady=6)
            if cur:
                t.insert("1.0", str(cur))
            t.bind("<KeyRelease>", lambda e: (self._save_answer(q), self._refresh_nav()))
            self._answers_vars[q.id] = t

        self.progress_var.set("第 %d/%d 题" % (self._cur_idx+1, len(self._questions)))
        self._refresh_nav()
        self._refresh_upload_lbl()

    def _refresh_nav(self):
        """答题卡颜色：当前 / 已答 / 未答。"""
        if not hasattr(self, "nav_btns"):
            return
        for i, b in enumerate(self.nav_btns):
            q = self._questions[i]
            if i == self._cur_idx:
                b.configure(bg=TH.NAV_CUR, fg=TH.WHITE)
            elif self.state.answers.get(q.id):
                b.configure(bg=TH.NAV_DONE, fg=TH.PRIMARY_DK)
            else:
                b.configure(bg=TH.NAV_BG, fg=TH.TEXT_SUB)

    def _save_answer(self, q=None):
        if q is None:
            q = self._questions[self._cur_idx]
        v = self._answers_vars.get(q.id)
        if v is None:
            return
        if q.type in (SINGLE, JUDGE):
            ans = v.get()
        elif q.type == MULTIPLE:
            ans = [k for k, b in v.items() if b.get()]
        else:
            ans = v.get("1.0", "end").strip()
        self.state.answers[q.id] = ans
        self._save()

    def _prev_q(self):
        if self._cur_idx > 0:
            self._save_answer()
            self._show_question(self._questions[self._cur_idx-1])

    def _next_q(self):
        if self._cur_idx < len(self._questions)-1:
            self._save_answer()
            self._show_question(self._questions[self._cur_idx+1])

    def _request_network(self):
        """输入监考密钥 → 解除考试监视（键盘钩子/AI监测/锁网），考试继续。"""
        expect_hash = (getattr(self.cfg, "unlock_key_hash", "") or
                       getattr(self.cfg, "network_token_hash", ""))
        if expect_hash:
            if getattr(self, "unlocked", False):
                messagebox.showinfo("提示", "考试监视已解除，无需重复输入。")
                return
            key = simpledialog.askstring("解除考试监视", "请输入监考人提供的解除密钥：", show="*")
            if not key or SEC.token_hash(key) not in (
                    getattr(self.cfg, "unlock_key_hash", ""),
                    getattr(self.cfg, "network_token_hash", "")):
                messagebox.showerror("错误", "密钥无效，请联系监考人。")
                self.state.event("unlock_key_fail", "考生输入了错误的解除密钥")
                self._save()
                return
        if not messagebox.askyesno("解除考试监视",
                                   "输入密钥正确。解除后将关闭键盘屏蔽与网络锁定，考试继续计时。是否解除？"):
            return
        # 正式解除监视
        self.unlocked = True
        self.state.candidate["_unlocked"] = True
        self.kbd.unhook()
        self.ai_watcher.stop()
        ok = self.net.restore()
        self.state.event("exam_unlocked", "考生凭监考密钥解除考试监视，网络恢复=%s" % ok)
        self._save()
        if hasattr(self, "net_btn"):
            self.net_btn.configure(text="监视已解除")
        messagebox.showinfo("提示", "考试监视已解除，网络已恢复（%s）。" % ("成功" if ok else "网卡恢复失败，请在控制面板手动启用"))

    def _check_network_violation(self):
        """被本程序禁用的网卡若被强行重新启用 → 判失败。

        检测本身要跑 PowerShell（约 1~2 秒），必须在后台线程做，
        否则每 2 秒就会冻结界面。互斥锁防止后台任务堆积。
        """
        if (not getattr(self, "unlocked", False)
                and self.cfg.ac_network_lock
                and getattr(self.cfg, "fail_on_network", True)):
            if self._net_check_busy:
                return
            self._net_check_busy = True
            def check():
                return self.net.forced_up_count()
            def done(n):
                self._net_check_busy = False
                if (getattr(self, "_failed", False) or getattr(self, "unlocked", False)
                        or n is None or isinstance(n, Exception)):
                    return
                if n and n > 0:
                    self._net_violations += n
                    self.state.event("network_violation",
                                     "检测到 %d 个被锁网卡被强行启用（控制面板/WiFi，未使用密钥）" % n)
                    self._fail_exam("未经许可在控制面板/WiFi 强行启动网络（未输入解除密钥）")
            self._bg(check, done)

    def _fail_exam(self, reason):
        """考试失败：立即结束、记违规、生成失败报告。"""
        if getattr(self, "_failed", False):
            return
        self._failed = True
        if self._tick_id:
            try:
                self.root.after_cancel(self._tick_id)
            except Exception:
                pass
        self.state.submit_ts = self.clock.now()
        self.state.submit_wall = time.time()
        self.state.status = "failed"
        self.state.event("exam_failed", reason)
        self.ai_watcher.stop()
        try:
            self.kbd.unhook()
        except Exception:
            pass
        self._save()
        rpath = self._write_report(reason=reason, failed=True)
        self._failed = False  # 允许 atexit 兜底判断已完成
        messagebox.showerror("考试失败",
            "因违规行为考试已判定失败：\n" + reason +
            "\n\n失败报告（乱码文档）已生成在：\n" + (rpath or "桌面\\监考报告\\") +
            "\n出题人请用『文档破译器』破译查看。")
        self._failed = True
        try:
            self.store.clear()  # 失败不留可恢复状态
        except Exception:
            pass
        self.root.destroy()

    def _tick(self):
        remain = int(self.cfg.duration_minutes*60 - (self.clock.now()-self.state.start_ts))
        if remain <= 0:
            self.time_var.set("00:00")
            messagebox.showwarning("时间到", "考试时间结束，系统将自动交卷。")
            self._submit(auto=True)
            return
        # 每 2 秒检测一次控制面板/WiFi 强行恢复网络
        ticks = getattr(self, "_tick_count", 0) + 1
        self._tick_count = ticks
        if ticks % 2 == 0:
            self._check_network_violation()
        self.time_var.set("%02d:%02d" % (remain//60, remain%60))
        self._tick_id = self.root.after(1000, self._tick)

    # ---------- 交卷 & 判分 ----------
    def _submit(self, auto=False):
        if not messagebox.askyesno("交卷确认", "确定交卷吗？交卷后将自动判分且不可再修改。" if not auto else "考试时间到，系统自动交卷。"):
            if auto:
                self.root.after(1000, lambda: self._submit(auto=True))
            return
        self._save_answer()
        if self._tick_id:
            self.root.after_cancel(self._tick_id)
        self.state.submit_ts = self.clock.now()
        self.state.submit_wall = time.time()
        self.state.status = "submitted"
        self.state.event("submit", "自动交卷" if auto else "考生主动交卷")
        self.ai_watcher.stop()
        # 交卷瞬间再做一次 AI 服务检测
        try:
            final_ai = anticheat.detect_local_ai()
            if final_ai["suspected"]:
                for s in final_ai["signs"]:
                    if s not in self.local_ai_signs:
                        self.local_ai_signs.append(s)
                        self.state.event("local_ai_detected", s)
        except Exception:
            pass

        # 恢复网络（交卷后释放防护）
        if self.cfg.ac_network_lock:
            self.net.restore()
            self.state.event("network_restore", "交卷后恢复网络")

        results, total, full = grade_all(self._questions, self.state.answers, self.cfg,
                                         answer_key=self.answer_key)
        self.state.result = results
        self.state.total_score = total
        self.state.full_score = full
        self._save()

        # 生成只读报告（固定写到桌面\监考报告，方便找到）
        rpath = self._write_report(reason="", failed=False)

        # 卸载防护
        self.kbd.unhook()
        anticheat.restore_taskbar()

        self._show_result(rpath)

    def _write_report(self, reason: str = "", failed: bool = False) -> str:
        """生成只读【乱码文档】到 桌面\\监考报告\\，返回路径。
        文档用子体内嵌的公钥加密成乱码，只有出题人的『文档破译器』能还原。
        失败考试同样生成文档。
        """
        outdir = os.path.join(os.path.expanduser("~"), "Desktop", "监考报告")
        os.makedirs(outdir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        name = "%s%s_%s%s" % (
            "考试失败_" if failed else "",
            self.state.candidate.get("name", "考生"),
            stamp, doccrypto.EXT)
        rpath = os.path.join(outdir, name)
        try:
            cand_map = dict(self.state.candidate.get("_answer_media", {}))
            report = build_report(self.state, self.pkg.secret, self.vm,
                                  qmap=getattr(self, "_qmap", {}),
                                  candidate_media_map=cand_map,
                                  local_ai_signs=self.local_ai_signs)
            report["failed"] = failed
            report["fail_reason"] = reason
            # 先用出题人私钥（内嵌混淆）签名，再用文档公钥加密成乱码
            signed = SEC.sign_report(report, self.priv_pem) if self.priv_pem \
                else storage_sign_fallback(report, self.pkg.secret)
            doccrypto.write_doc(rpath, signed, getattr(self.cfg, "doc_pub", ""))
            self.state.report_path = rpath
            self._save()
            # 附一个导航说明 txt，告诉出题人到哪找文档破译器
            try:
                with open(os.path.join(outdir, "README_报告说明.txt"), "w", encoding="utf-8") as f:
                    f.write("监考报告为乱码文档（.jmb），防止考生篡改/偷看。\n"
                            "出题人请用同目录生成的『文档破译器.exe』破译，只有它能还原明文并验签。\n"
                            "记事本直接打开看到的是乱码，属正常现象。\n")
            except Exception:
                pass
            return rpath
        except Exception as e:
            # 兜底：加密失败也不能卡住交卷，写一个最小化乱码文档或明文
            try:
                minimal = {"candidate": self.state.candidate,
                           "total_score": self.state.total_score,
                           "failed": failed, "fail_reason": reason, "error": str(e)}
                pub = getattr(self.cfg, "doc_pub", "")
                if pub:
                    doccrypto.write_doc(rpath, {"payload": minimal}, pub)
                else:
                    with open(rpath, "w", encoding="utf-8") as f:
                        json.dump(minimal, f, ensure_ascii=False, indent=2)
                return rpath
            except Exception:
                return ""

    def _show_result(self, rpath):
        self._clear()
        TH.header(self.root, "监考系统", "考试结束 · 成绩报告")
        page = ttk.Frame(self.root, style="BG.TFrame", padding=18)
        page.pack(fill="both", expand=True)

        passed = self.state.total_score >= self.cfg.pass_score
        hero = TH.card(page, padding=16)
        hero.pack(fill="x")
        tk.Label(hero, text="考试结束", font=(TH.FONT, 20, "bold"),
                 fg=TH.PRIMARY_DK, bg=TH.WHITE).pack(anchor="w")
        score_card = tk.Frame(hero, bg=TH.PRIMARY_LT if passed else "#FEE2E2", padx=16, pady=12)
        score_card.pack(fill="x", pady=(10, 6))
        scolor = TH.OK if passed else TH.WARN
        tk.Label(score_card, text="%g / %g" % (self.state.total_score, self.state.full_score),
                 font=(TH.FONT, 30, "bold"), fg=scolor, bg=score_card["bg"]).pack(side="left")
        tk.Label(score_card, text="  " + ("通过 ✓" if passed else "未通过 ✗"),
                 font=(TH.FONT, 15, "bold"), fg=scolor, bg=score_card["bg"]).pack(side="left", pady=10)

        tbl = ttk.LabelFrame(page, text="逐题详情", style="Card.TLabelframe", padding=8)
        tbl.pack(fill="both", expand=True, pady=(10, 6))
        cols = ("题号", "题型", "得分", "评语")
        tree = ttk.Treeview(tbl, columns=cols, show="headings", height=13)
        for c in cols:
            tree.heading(c, text=c)
            tree.column(c, width=100 if c != "评语" else 460, anchor="w")
        for i, r in enumerate(self.state.result):
            q = self._qmap.get(r["question_id"])
            tree.insert("", "end", values=(i+1, QTYPE_LABELS.get(q.type, "") if q else "",
                                           "%g/%g" % (r["score"], r["full_score"]),
                                           r.get("ai_feedback", "")))
        tree.pack(fill="both", expand=True)

        tk.Label(page, text="只读报告：" + rpath, font=(TH.FONT, 9),
                 fg=TH.TEXT_SUB, bg=TH.BG).pack(anchor="w", pady=(6, 0))
        tk.Label(page, text="报告已加密成乱码文档（.jmb），签字防篡改；只有出题人的『文档破译器』能破译并校验。",
                 font=(TH.FONT, 9), fg=TH.TEXT_SUB, bg=TH.BG).pack(anchor="w")
        btns = ttk.Frame(page, style="BG.TFrame")
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="更新准备", style="Ghost.TButton", command=self._prepare_update).pack(side="left")
        ttk.Button(btns, text="校验报告完整性", style="Ghost.TButton", command=lambda: messagebox.showinfo(
            "校验说明",
            "报告是加密的乱码文档，请在出题人的『文档破译器』中破译，\n"
            "破译器会自动完成 Ed25519 签名校验。\n\n文档路径：" + rpath)).pack(side="left")
        ttk.Button(btns, text="退出", style="Primary.TButton", command=self.root.destroy).pack(side="right")

    def _on_close(self):
        """退出即视为考试失败：记违规、生成失败报告，然后退出。"""
        if getattr(self, "_failed", False):
            self.root.destroy()
            return
        if getattr(self, "unlocked", False) or self.state.status not in ("running",):
            # 已解除监视或已交卷/未开考：普通退出即可
            try:
                self.kbd.unhook()
            except Exception:
                pass
            self.root.destroy()
            return
        if messagebox.askokcancel(
                "退出即考试失败",
                "考试进行中退出将直接判定本次考试【失败】，并自动生成失败报告。\n"
                "此操作不可撤销，也没有『恢复未完成考试』功能。确定退出吗？"):
            self._fail_exam("考生中途退出考试（退出即视为失败）")

    def _clear(self):
        for w in self.root.winfo_children():
            w.destroy()

    def _save(self):
        self.store.save(self.state)

    # ---------- 更新准备 ----------
    def _prepare_update(self):
        """生成更新准备清单：记录当前版本/配置摘要/题库指纹，方便母体后续升级。
        不会修改考试内容，只是把升级所需信息写到桌面，供出题人核对。"""
        import hashlib
        try:
            info = {
                "app": "监考系统·子体",
                "version": VER.APP_VERSION,
                "version_tag": VER.VERSION_TAG,
                "build_date": VER.BUILD_DATE,
                "prepared_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "exam_title": self.cfg.title,
                "question_count": len(self.pkg.questions),
                "exam_data_sha256": hashlib.sha256(
                    json.dumps(self.pkg.to_dict(), ensure_ascii=False,
                               sort_keys=True).encode("utf-8")).hexdigest(),
                "features": ["密钥解除监视", "控制面板强开WiFi判失败", "退出即失败",
                             "失败也生成文档", "文档乱码+破译器", "更新准备"],
            }
            outdir = os.path.join(os.path.expanduser("~"), "Desktop", "监考报告")
            os.makedirs(outdir, exist_ok=True)
            path = os.path.join(outdir, "更新准备清单.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
            messagebox.showinfo("更新准备完成", "已生成更新准备清单：\n" + path)
        except Exception as e:
            messagebox.showerror("更新准备失败", str(e))


def _selftest_data():
    """隐藏自检：验证子体 exe 能从自身尾部读到题库。结果写入固定文件。"""
    res = os.path.join(os.environ.get("TEMP", "."), "child_selftest_result.txt")
    try:
        blob = tail_data.read_tail()
        if not blob:
            content = "FAIL: no tail data (exe=%s)" % sys.executable
        else:
            exam = blob.get("exam", {})
            qs = exam.get("questions", [])
            content = "OK: %d questions, title=%s" % (len(qs), exam.get("config", {}).get("title", "?"))
    except Exception as e:
        content = "FAIL: " + str(e)
    with open(res, "w", encoding="utf-8") as f:
        f.write(content)


def main():
    if "--selftest" in sys.argv:
        try:
            _selftest_data()
        except Exception as _e:
            try:
                with open(os.path.join(os.environ.get("TEMP", "."), "child_boot_err.txt"), "w", encoding="utf-8") as _f:
                    import traceback
                    _f.write(traceback.format_exc())
            except Exception:
                pass
        return
    root = tk.Tk()
    root.geometry("900x680")
    try:
        ExamApp(root)
        root.mainloop()
    except Exception:
        import traceback
        try:
            with open(os.path.join(os.environ.get("TEMP", "."), "child_boot_err.txt"), "w", encoding="utf-8") as _f:
                _f.write(traceback.format_exc())
        except Exception:
            pass


if __name__ == "__main__":
    main()
