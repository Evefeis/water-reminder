# -*- coding: utf-8 -*-
"""
桌面悬浮窗：常驻桌面的 Tom，点击记水、拖动挪位。

从 TaskbarDisplay 里抽出来的独立类，通过 host 拿它需要的东西，
避免和任务栏那套复杂的挂靠/几何逻辑搅在一起。

Host（TaskbarDisplay）需要提供的接口：
    host.tk / host.root / host.app / host.cfg
    host.TRANSPARENT_KEY / host.DRAG_THRESHOLD / host._fg
    host._no_activate(win, topmost)
    host._avatar_key()          -> 当前该显示的表情 key
    host._status()              -> (drunk, total, remain, pct)
    host._defer(fn, *args)      -> 丢到主线程延后执行
    host._record(amount)        -> 记一笔
    host._ask_amount()          -> 自定义水量输入面板

与任务栏窗口的关键差别：**不挂任务栏**。挂成任务栏子窗口会被父窗口
裁剪，出不了任务栏那一行 —— 而悬浮窗要能在桌面任意位置拖。
顶层 + topmost 在桌面区域不会被任务栏盖住（它俩不在同一块地方抢）。
"""
import ctypes
import time
from ctypes import wintypes

from .assets import avatar_pil, tom_photo_bytes
from .config import (
    CFG_FLOAT_ENABLED,
    CFG_FLOAT_POS,
    FLOAT_AV_PX,
    FLOAT_H,
    FLOAT_ITEMS,
    FLOAT_MENU_ROW,
    FLOAT_MENU_W,
    FLOAT_SAVE_MS,
    FLOAT_W,
)
from .storage import log_error, save_config


class FloatWindow:
    """桌面悬浮窗。host 负责给 Tk 上下文，这里只管悬浮窗自己的事。"""

    def __init__(self, host):
        self._host = host
        self._win = None
        self._canvas = None
        self._av = None
        self._av_item = None
        self._av_last_key = None
        self._menu = None
        self._drag = None
        self._save_job = None
        self._anim_job = None
        self._sig = None

        # 开关来自配置；位置独立保存（屏幕坐标，不受任务栏重建影响）。
        # 默认开启：Tom 才是这个产品的脸，任务栏那行字更像后台服务。
        # 老用户如果手动关过，配置里有 False，会被尊重。
        self._enabled = bool(host.cfg.get(CFG_FLOAT_ENABLED, True))
        self._pos = host.cfg.get(CFG_FLOAT_POS)      # [x, y] 屏幕坐标

    # ---------- 对外状态 ----------
    @property
    def enabled(self):
        return self._enabled

    @property
    def menu_open(self):
        return self._menu is not None

    @property
    def dragging(self):
        return self._drag is not None

    # ---------- 建窗 / 销毁 / 开关 ----------
    def build(self):
        """
        建悬浮窗：顶层无边框 + 键色抠图 + 常驻最前。
        可重复调用（已建则直接返回）。
        """
        host = self._host
        if not self._enabled or self._win is not None:
            return
        try:
            tk = host.tk
            win = tk.Toplevel(host.root)
            win.overrideredirect(True)
            win.configure(bg=host.TRANSPARENT_KEY)
            win.attributes("-topmost", True)
            # 点击不抢焦点（否则会把用户正在打字的窗口踢到后台）
            host._no_activate(win, topmost=True)

            c = tk.Canvas(win, bg=host.TRANSPARENT_KEY,
                          width=FLOAT_W, height=FLOAT_H,
                          highlightthickness=0, bd=0)
            c.pack(fill="both", expand=True)
            win.geometry(f"{FLOAT_W}x{FLOAT_H}+{(self._pos or [0, 0])[0]}"
                         f"+{(self._pos or [0, 0])[1]}")
            win.deiconify()

            # 抠图必须放在最末（和任务栏窗口同一条铁律：先建窗、后抠图）
            win.attributes("-transparentcolor", host.TRANSPARENT_KEY)
            win.update()

            self._win = win
            self._canvas = c
            # 位置兜底：没存过、或存到屏幕外，就放到主屏右下角往上一点
            if not self._pos_ok(self._pos):
                sw = win.winfo_screenwidth()
                sh = win.winfo_screenheight()
                self._pos = [sw - FLOAT_W - 40, sh - FLOAT_H - 120]
            self.place(force=True)
            self.refresh(force=True)
            log_error(f"悬浮窗已建: {self._pos}")
        except Exception as e:
            log_error(f"build float window failed: {e}")
            self._win = None

    def destroy(self):
        """拆掉悬浮窗（含选项面板），状态清零。"""
        self.close_menu()
        w = self._win
        self._win = None
        self._canvas = None
        self._av = None
        self._av_item = None
        self._av_last_key = None
        self._drag = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def toggle(self):
        """托盘菜单里的开关。"""
        host = self._host
        self._enabled = not self._enabled
        host.cfg[CFG_FLOAT_ENABLED] = self._enabled
        save_config(host.cfg)
        if self._enabled:
            self.build()
        else:
            self.destroy()
        host.app.notify("悬浮窗已开启" if self._enabled else "悬浮窗已关闭",
                        "Tom 会浮在桌面上，单击它记录喝水"
                        if self._enabled else "")

    # ---------- 绘制 ----------
    def place(self, force=False):
        """把悬浮窗摆到 _pos（屏幕坐标）。"""
        if self._win is None:
            return
        if not self._pos_ok(self._pos):
            return
        try:
            x, y = int(self._pos[0]), int(self._pos[1])
            self._win.geometry(f"{FLOAT_W}x{FLOAT_H}+{x}+{y}")
            if force:
                self._win.update_idletasks()
        except Exception as e:
            log_error(f"place float failed: {e}")

    def _avatar(self):
        """悬浮窗用的 PhotoImage：按当前阶段现渲染一张（尺寸独立于任务栏）。"""
        host = self._host
        key = host._avatar_key()
        if self._av_last_key == key and self._av is not None:
            return self._av
        try:
            src = avatar_pil(key)
            if src is None:
                self._av = None
                self._av_last_key = key
                return None
            self._av = host.tk.PhotoImage(
                data=tom_photo_bytes(src, FLOAT_AV_PX), master=self._win)
            self._av_last_key = key
            return self._av
        except Exception as e:
            log_error(f"float avatar failed: {e}")
            self._av = None
            return None

    def refresh(self, force=False):
        """重画悬浮窗（Tom + 当前进度）。签名没变就跳过，避免无谓重绘。"""
        host = self._host
        w = self._win
        if w is None or self._canvas is None:
            return
        try:
            _, _, _, pct = host._status()
            sig = f"{host._avatar_key()}|{pct}"
            if not force and sig == self._sig:
                return
            self._sig = sig
            c = self._canvas
            c.delete("all")
            av = self._avatar()
            cx, cy = FLOAT_W // 2, FLOAT_H // 2
            if av is not None:
                # 记录 item id，动画时改坐标用
                self._av_item = c.create_image(cx, cy, image=av)
            else:
                # 素材缺失的兜底：画个圆 + 百分比，至少还有信息量
                self._av_item = c.create_oval(
                    cx - 28, cy - 28, cx + 28, cy + 28,
                    fill="#1F6FEB", outline="")
                c.create_text(cx, cy, text=f"{pct}%", fill="#FFFFFF",
                              font=("微软雅黑", 14, "bold"))
            # 底部进度条：一眼看出喝完没
            bar_w = FLOAT_W - 40
            x0 = (FLOAT_W - bar_w) // 2
            y0 = FLOAT_H - 14
            c.create_rectangle(x0, y0, x0 + bar_w, y0 + 5,
                               fill="#30363D", outline="")
            fill_w = int(bar_w * pct / 100)
            if fill_w > 0:
                c.create_rectangle(x0, y0, x0 + fill_w, y0 + 5,
                                   fill="#3FB950", outline="")
            c.create_text(cx, FLOAT_H - 26, text=f"{pct}%",
                          fill=host._fg, font=("微软雅黑", 8, "bold"),
                          anchor="s")
            if force:
                w.update_idletasks()
        except Exception as e:
            log_error(f"refresh float failed: {e}")

    def _play_drink_anim(self):
        """
        喝水动作（无新素材）：Tom 快速「抬起—放下」两下，配一个向上小跳。

        用 canvas.coords 平移 create_image 的 item —— 只改坐标不重建
        PhotoImage，开销极小。做完一定复位到正中，避免累积漂移。
        """
        host = self._host
        c = self._canvas
        item = self._av_item
        if c is None or item is None:
            return
        cx, cy = FLOAT_W // 2, FLOAT_H // 2
        frames = [(0, 0), (-6, 3), (0, 0), (-6, 3), (0, 0)]

        def step(i):
            if i >= len(frames):
                try:
                    c.coords(item, cx, cy)
                except Exception:
                    pass
                self._anim_job = None
                return
            dy, _ = frames[i]
            try:
                c.coords(item, cx, cy + dy)
            except Exception:
                return
            self._anim_job = host.root.after(90, lambda: step(i + 1))

        step(0)

    # ---------- 选项面板 ----------
    def _popup_menu(self):
        """在悬浮窗左侧弹出「喝 30 / 喝 50 / 自定义」选项。"""
        host = self._host
        if self._menu is not None or self._win is None:
            return
        try:
            tk = host.tk
            r = self._geom()
            if r is None:
                return
            fx, fy, fw, fh = r
            rows = len(FLOAT_ITEMS)
            mh = rows * FLOAT_MENU_ROW
            mx = fx - FLOAT_MENU_W - 6
            my = fy + (fh - mh) // 2
            # 贴左边缘时改到右边，别飞出屏幕
            if mx < 0:
                mx = fx + fw + 6

            m = tk.Toplevel(host.root)
            m.overrideredirect(True)
            m.attributes("-topmost", True)
            m.configure(bg="#0D1117")
            m.geometry(f"{FLOAT_MENU_W}x{mh}+{mx}+{my}")
            host._no_activate(m, topmost=True)

            c = tk.Canvas(m, bg="#161B22", width=FLOAT_MENU_W, height=mh,
                          highlightthickness=1, bd=0)
            c.configure(highlightbackground="#2D333B")
            c.pack(fill="both", expand=True)
            for i, (label, _amt) in enumerate(FLOAT_ITEMS):
                y0 = i * FLOAT_MENU_ROW
                c.create_rectangle(0, y0, FLOAT_MENU_W, y0 + FLOAT_MENU_ROW,
                                   fill="#161B22" if i % 2 == 0 else "#1C2128",
                                   outline="", tags=f"row{i}")
                c.create_text(14, y0 + FLOAT_MENU_ROW // 2, text=label,
                              fill="#E6EDF3", anchor="w",
                              font=("微软雅黑", 10), tags=f"row{i}")
            c.create_line(0, 0, 0, mh, fill="#2D333B")
            m.update()
            self._menu = m
            log_error("悬浮窗选项面板已弹出")
        except Exception as e:
            log_error(f"popup float menu failed: {e}")
            self.close_menu()

    def close_menu(self):
        m = self._menu
        self._menu = None
        if m is not None:
            try:
                m.destroy()
            except Exception:
                pass

    def choose(self, idx):
        """点了选项面板的第 idx 项（按下抬起落在同一行才算，防误触）。"""
        host = self._host
        self.close_menu()
        if idx is None or not (0 <= idx < len(FLOAT_ITEMS)):
            return
        _label, amt = FLOAT_ITEMS[idx]
        if amt <= 0:
            host._ask_amount()          # 「自定义…」复用现有输入面板
            return
        try:
            host._record(amt)
        except Exception as e:
            log_error(f"float record failed: {e}")
            return
        self._play_drink_anim()

    # ---------- 输入：命中判定 / 拖动 ----------
    def _geom(self):
        """
        悬浮窗当前的屏幕矩形 (x, y, w, h)，取不到返回 None。

        ★ 用 Win32 GetWindowRect 而不是 Tk 的 winfo_rootx/width：钩子给的是
        屏幕物理坐标，Tk 那套在 overrideredirect + 多显示器/高 DPI 下偶尔
        和物理坐标差一截，导致「明明点在窗口上却判定 miss」。
        """
        w = self._win
        if w is None:
            return None
        try:
            hwnd = int(w.winfo_id())
            r = wintypes.RECT()
            if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
                return (r.left, r.top, r.right - r.left, r.bottom - r.top)
        except Exception:
            pass
        try:
            return (w.winfo_rootx(), w.winfo_rooty(),
                    w.winfo_width(), w.winfo_height())
        except Exception:
            return None

    def hit(self, x, y):
        """屏幕坐标是否落在悬浮窗上（含左侧展开的选项面板，放宽 2px）。"""
        r = self._geom()
        if r:
            fx, fy, fw, fh = r
            if fx - 2 <= x <= fx + fw + 2 and fy - 2 <= y <= fy + fh + 2:
                return True
        if self._menu is not None:
            try:
                m = self._menu
                if m.winfo_viewable():
                    mx, my = m.winfo_rootx(), m.winfo_rooty()
                    mw, mh = m.winfo_width(), m.winfo_height()
                    if mx - 2 <= x <= mx + mw + 2 and my - 2 <= y <= my + mh + 2:
                        return True
            except Exception:
                pass
        return False

    def menu_hit(self, x, y):
        """
        屏幕坐标落在选项面板的第几行（不在面板上返回 None）。

        和 _geom 同理：用 Win32 矩形，别用 Tk 的 winfo_*。
        """
        m = self._menu
        if m is None:
            return None
        try:
            hwnd = int(m.winfo_id())
            u32 = ctypes.windll.user32
            if not u32.IsWindowVisible(hwnd):
                return None
            r = wintypes.RECT()
            if not u32.GetWindowRect(hwnd, ctypes.byref(r)):
                return None
            mx, my = r.left, r.top
            mw, mh = r.right - r.left, r.bottom - r.top
            if not (mx <= x <= mx + mw and my <= y <= my + mh):
                return None
            idx = int((y - my) // FLOAT_MENU_ROW)
            if 0 <= idx < len(FLOAT_ITEMS):
                return idx
        except Exception as e:
            log_error(f"float menu hit failed: {e}")
        return None

    def on_press(self, x, y):
        """悬浮窗上的按下：准备拖动（单击/拖动的区分在松手时做）。"""
        r = self._geom()
        if r is None:
            return
        self._drag = {"sx": x, "sy": y,
                      "ox": int(self._pos[0]),
                      "oy": int(self._pos[1]), "moved": False,
                      "seen": time.time()}

    def on_release(self, x=None, y=None):
        """
        松手：没拖动就是单击 -> 开/关选项面板；拖动过就记住位置。

        ★ 双保险：轮询（track_drag）是主路径，能实时跟手；但它依赖
        GetAsyncKeyState，而**外部进程用 mouse_event 注入的点击不一定更新
        该状态**（实测：程序自己测时能跟手，脚本注入时读不到按下）。
        所以这里再用「抬起坐标 - 按下坐标」兜一次：只要位移过阈值就认定
        是拖动，并按抬起点落位。两条路径互补，任何一条可用都能拖。
        """
        d = self._drag
        self._drag = None
        if d is None:
            return
        if not d["moved"] and x is not None and y is not None:
            dx, dy = x - d["sx"], y - d["sy"]
            if max(abs(dx), abs(dy)) >= self._host.DRAG_THRESHOLD:
                d["moved"] = True
                self._pos = [d["ox"] + dx, d["oy"] + dy]
                self.place(force=True)
        if d["moved"]:
            self._schedule_save()
        else:
            if self._menu is not None:
                self.close_menu()
            else:
                self._popup_menu()

    def track_drag(self):
        """
        拖动时跟住光标（由 TaskbarDisplay 的 30ms 轮询驱动）。

        返回 True 表示「正在拖悬浮窗」，调用方此时应跳过任务栏拖动逻辑。
        钩子只放行点击事件，移动事件一律丢弃（否则每秒上百条会拖慢系统），
        所以这里主动轮询光标位置和左键状态来补。

        松手后不立刻收尾：左键的物理状态是「立刻」变化的，而抬起事件要排队
        等下一轮轮询才拿得到。如果抢先判断「已经松手」就把拖动状态清掉，
        那个抬起事件到达时就会因为状态为空而被直接丢弃 —— 表现为「点了没
        反应」，而且是随机复现。所以松手后留给抬起事件去处理，只在事件真
        的丢了（2 秒还没到）时才兜底。
        """
        d = self._drag
        if not d:
            return False
        u32 = ctypes.windll.user32
        if u32.GetAsyncKeyState(0x01) & 0x8000:
            d["seen"] = time.time()
            pt = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(pt))
            dx, dy = pt.x - d["sx"], pt.y - d["sy"]
            if (not d["moved"]
                    and abs(dx) <= self._host.DRAG_THRESHOLD
                    and abs(dy) <= self._host.DRAG_THRESHOLD):
                return True                 # 手抖不算拖动，但确实在拖它
            d["moved"] = True
            self.close_menu()               # 拖走时收起面板
            self._pos = [d["ox"] + dx, d["oy"] + dy]
            self.place()
            return True
        if time.time() - d.get("seen", 0) > 2.0:
            self._drag = None
            self._schedule_save()
        return True

    # ---------- 位置持久化 ----------
    def _pos_ok(self, pos):
        """位置是否可信：必须有一部分落在某块屏幕内（换分辨率/拔显示器后失效）"""
        if not pos or len(pos) != 2:
            return False
        try:
            x, y = int(pos[0]), int(pos[1])
        except Exception:
            return False
        u32 = ctypes.windll.user32
        vx = u32.GetSystemMetrics(76)        # SM_XVIRTUALSCREEN
        vy = u32.GetSystemMetrics(77)
        vw = u32.GetSystemMetrics(78)
        vh = u32.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            return True
        # 至少要留 24px 在可见区域内，否则用户根本够不着
        return (x + FLOAT_W > vx + 24 and x < vx + vw - 24
                and y + FLOAT_H > vy + 24 and y < vy + vh - 24)

    def _schedule_save(self):
        """拖完稍等再存盘，避免拖动过程中疯狂写文件"""
        host = self._host
        if self._save_job is not None:
            try:
                host.root.after_cancel(self._save_job)
            except Exception:
                pass
        self._save_job = host.root.after(FLOAT_SAVE_MS, self._save_pos)

    def _save_pos(self):
        self._save_job = None
        host = self._host
        try:
            host.cfg[CFG_FLOAT_POS] = [int(self._pos[0]), int(self._pos[1])]
            save_config(host.cfg)
        except Exception as e:
            log_error(f"save float pos failed: {e}")
