# -*- coding: utf-8 -*-
"""
今日喝水曲线窗口：累计曲线 + 目标线 + 进度基准线 + 午休底纹。

从 TaskbarDisplay 里抽出来的独立类。

Host（TaskbarDisplay）需要提供的接口：
    host.tk / host.app
    host._avatar_key()   -> 当前该显示的表情 key（头像用）

新功能（原来没有）：
    - 可往前翻看最近 7 天（含今天），数据来自 history/ 存档
      （FLOAT_CHART_DAYS 之前定义了但从没用过，现在真正用上）
    - 「＋100ml」不再销毁整窗重建，头部数字原地更新，不闪
"""
import datetime as dt

from .assets import avatar_pil, tom_photo_bytes
from .config import (
    CHART_ACCENT,
    CHART_BG,
    CHART_CARD,
    CHART_CARD_HI,
    CHART_FG,
    CHART_FILL,
    CHART_GRID,
    CHART_H,
    CHART_MUTED,
    CHART_OK,
    CHART_PAD_B,
    CHART_PAD_L,
    CHART_PAD_R,
    CHART_PAD_T,
    CHART_W,
    CHART_WARN,
    FLOAT_CHART_DAYS,
    TOTAL_WATER_ML,
)
from .schedule import (
    effective_elapsed_min,
    effective_total_min,
    lunch_window,
    work_window,
)
from .storage import load_history, log_error


class ChartWindow:
    """喝水曲线窗口。"""

    def __init__(self, host):
        self._host = host
        self._win = None
        self._canvas = None
        self._points = []
        self._day_offset = 0          # 0 = 今天，1 = 昨天……
        # 头部控件引用（原地更新用，避免整窗重建）
        self._lbl_av = None
        self._av_img = None
        self._lbl_drunk = None
        self._lbl_total = None
        self._lbl_pct = None
        self._lbl_date = None
        self._lbl_sub_left = None
        self._lbl_sub_right = None
        self._btn_prev = None
        self._btn_next = None

    # ---------- 打开 / 关闭 ----------
    def show(self):
        """在主线程里打开/前置曲线窗口。"""
        win = self._win
        if win is not None:
            try:
                win.deiconify()
                win.lift()
                win.focus_force()
                return
            except Exception:
                self._win = None
        self._day_offset = 0
        self._build()

    def close(self):
        win = self._win
        self._win = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    # ---------- 数据 ----------
    def _day_data(self):
        """
        返回 (date, data, is_today)。
        历史天没有存档时 data 为 None，界面显示「这天没有记录」。
        """
        if self._day_offset == 0:
            return dt.date.today(), self._host.app.data, True
        target = (dt.date.today()
                  - dt.timedelta(days=self._day_offset)).isoformat()
        for h in load_history(limit=30):
            if h.get("date") == target:
                return dt.date.fromisoformat(target), h, False
        return dt.date.fromisoformat(target), None, False

    def _step_day(self, delta):
        new = self._day_offset + delta
        new = max(0, min(FLOAT_CHART_DAYS - 1, new))
        if new == self._day_offset:
            return
        self._day_offset = new
        self.refresh()

    # ---------- 建窗 ----------
    def _build(self):
        host = self._host
        tk = host.tk

        win = tk.Toplevel()
        win.title("喝水曲线")
        win.configure(bg=CHART_BG)
        win.attributes("-topmost", True)
        # 注意：不要用 resizable(False, False) —— 它会让 tkinter 按子控件的
        # "请求尺寸"锁死窗口，而 Canvas 的请求尺寸不参与传播，结果窗口会
        # 被撑大并留出一大片空白。改用固定尺寸 + 布局完成后再锁死。
        win.geometry(f"{CHART_W + 36}x{CHART_H + 204}")
        win.resizable(False, False)
        self._win = win

        def _on_close():
            self._win = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _on_close)

        # ---- 顶部：概览 ----
        head = tk.Frame(win, bg=CHART_BG)
        head.pack(fill="x", padx=18, pady=(14, 6))

        self._lbl_av = tk.Label(head, bg=CHART_BG)
        self._lbl_av.pack(side="left", padx=(0, 12))

        self._lbl_drunk = tk.Label(head, bg=CHART_BG, fg=CHART_FG,
                                   font=("微软雅黑", 26, "bold"))
        self._lbl_drunk.pack(side="left")
        self._lbl_total = tk.Label(head, bg=CHART_BG, fg=CHART_MUTED,
                                   font=("微软雅黑", 11))
        self._lbl_total.pack(side="left", pady=(12, 0))
        self._lbl_pct = tk.Label(head, bg=CHART_BG, font=("微软雅黑", 18, "bold"))
        self._lbl_pct.pack(side="right", pady=(4, 0))

        # ---- 日期导航 ----
        nav = tk.Frame(win, bg=CHART_BG)
        nav.pack(fill="x", padx=18, pady=(0, 4))

        def _nav_btn(text, cmd):
            b = tk.Label(nav, text=text, bg=CHART_CARD, fg=CHART_FG,
                         font=("微软雅黑", 9), padx=12, pady=4, cursor="hand2")
            b.pack(side="left", padx=(0, 8))
            b.bind("<Button-1>", lambda e: cmd())
            b.bind("<Enter>", lambda e: b.configure(bg=CHART_CARD_HI))
            b.bind("<Leave>", lambda e: b.configure(bg=CHART_CARD))
            return b

        self._btn_prev = _nav_btn("◀ 前一天", lambda: self._step_day(1))
        self._lbl_date = tk.Label(nav, bg=CHART_BG, fg=CHART_MUTED,
                                  font=("微软雅黑", 9))
        self._lbl_date.pack(side="left", padx=(0, 8))
        self._btn_next = _nav_btn("后一天 ▶", lambda: self._step_day(-1))

        # ---- 图例 / 状态 ----
        sub = tk.Frame(win, bg=CHART_BG)
        sub.pack(fill="x", padx=18)
        self._lbl_sub_left = tk.Label(sub, bg=CHART_BG, font=("微软雅黑", 9))
        self._lbl_sub_left.pack(side="left")
        self._lbl_sub_right = tk.Label(sub, bg=CHART_BG, fg=CHART_MUTED,
                                       font=("微软雅黑", 9))
        self._lbl_sub_right.pack(side="right")

        # ---- 画布 ----
        # 显式指定 width/height 并禁用尺寸传播，避免被 pack 拉伸；
        # 否则 winfo_width() 会一直是 1，绘图坐标全错。
        cv = tk.Canvas(win, width=CHART_W, height=CHART_H,
                       bg=CHART_BG, highlightthickness=0)
        cv.pack(padx=10, pady=(8, 4))
        cv.pack_propagate(False)
        self._canvas = cv
        cv.bind("<Motion>", self._hover)
        cv.bind("<Leave>", lambda e: cv.delete("tip"))

        # ---- 底部按钮 ----
        bar = tk.Frame(win, bg=CHART_BG)
        bar.pack(fill="x", padx=18, pady=(2, 14))

        def _mk(text, cmd):
            b = tk.Label(bar, text=text, bg=CHART_CARD, fg=CHART_FG,
                         font=("微软雅黑", 9), padx=14, pady=6, cursor="hand2")
            b.pack(side="left", padx=(0, 8))
            b.bind("<Button-1>", lambda e: cmd())
            b.bind("<Enter>", lambda e: b.configure(bg=CHART_CARD_HI))
            b.bind("<Leave>", lambda e: b.configure(bg=CHART_CARD))
            return b

        _mk("＋100 ml", lambda: self.add(100))
        _mk("＋200 ml", lambda: self.add(200))
        _mk("刷新", self.refresh)
        _mk("关闭", self.close)

        # 居中显示
        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{(sw - w) // 2}+{max(40, (sh - h) // 3)}")

        self.refresh()

    # ---------- 刷新 ----------
    def add(self, amount):
        """曲线窗里的快捷记账：如果正在看历史天，先跳回今天再记。"""
        if self._day_offset != 0:
            self._day_offset = 0
        self._host.app.add(amount)
        self.refresh()

    def refresh(self):
        """头部原地更新 + 曲线重绘（不再销毁整窗，不闪）。"""
        if self._win is None:
            return
        try:
            day, d, is_today = self._day_data()
            self._refresh_header(day, d, is_today)
            cv = self._canvas
            cv.delete("all")
            self._points = []
            if d is not None:
                self._draw_chart(cv, d, day)
            else:
                cv.create_text(CHART_W // 2, CHART_H // 2,
                               text="这天没有记录", fill=CHART_MUTED,
                               font=("微软雅黑", 12))
        except Exception as e:
            log_error(f"chart refresh failed: {e}")

    def _refresh_header(self, day, d, is_today):
        host = self._host
        # 日期 + 翻页按钮状态
        self._lbl_date.config(text=day.isoformat()
                              + ("（今天）" if is_today else ""))
        self._btn_prev.configure(
            fg=CHART_MUTED if self._day_offset >= FLOAT_CHART_DAYS - 1
            else CHART_FG)
        self._btn_next.configure(
            fg=CHART_MUTED if self._day_offset <= 0 else CHART_FG)

        # Tom 大头像：打开窗口那一刻的状态（阶段 / 午休睡觉 / 暂停灰化）
        try:
            av_key = host._avatar_key()
            av_img = avatar_pil(av_key or "")
            if av_img is not None:
                self._av_img = host.tk.PhotoImage(
                    data=tom_photo_bytes(av_img, 48))
                self._lbl_av.configure(image=self._av_img)
            else:
                self._lbl_av.configure(image="")
                self._av_img = None
        except Exception as e:
            log_error(f"chart avatar failed: {e}")

        if d is None:
            self._lbl_drunk.config(text="—")
            self._lbl_total.config(text="")
            self._lbl_pct.config(text="", fg=CHART_MUTED)
            self._lbl_sub_left.config(text="这天没有记录", fg=CHART_MUTED)
            self._lbl_sub_right.config(text="")
            return

        drunk = d.get("drunk", 0)
        total = d.get("total", TOTAL_WATER_ML)
        pct = min(100, int(drunk / total * 100)) if total else 0
        self._lbl_drunk.config(text=f"{drunk}")
        self._lbl_total.config(text=f" / {total} ml")
        self._lbl_pct.config(text=f"{pct}%",
                             fg=CHART_OK if pct >= 100 else CHART_ACCENT)

        if is_today:
            ls, le = lunch_window()
            now = dt.datetime.now()
            ws, we = work_window(now)
            eff_elapsed = effective_elapsed_min(now, ws)
            eff_total = effective_total_min(now)
            expected = min(total, eff_elapsed / eff_total * total) if total else 0
            dev = drunk - expected
            if dev >= 30:
                tank, tcolor = f"超前 {dev:.0f} ml", CHART_OK
            elif dev <= -30:
                tank, tcolor = f"落后 {abs(dev):.0f} ml", CHART_WARN
            else:
                tank, tcolor = "进度正常", CHART_MUTED
            self._lbl_sub_left.config(
                text=f"此刻该喝 {expected:.0f} ml · {tank}", fg=tcolor)
        else:
            self._lbl_sub_left.config(
                text=f"全天共喝 {drunk} ml", fg=CHART_MUTED)
        self._lbl_sub_right.config(
            text=f"{len(d.get('logs') or [])} 笔记录")

    # ---------- 曲线绘制 ----------
    def _axes(self):
        """返回绘图区矩形 (x0, y0, x1, y1)"""
        return (CHART_PAD_L, CHART_PAD_T,
                CHART_W - CHART_PAD_R, CHART_H - CHART_PAD_B)

    @staticmethod
    def _time_to_x(mins, x0, x1, t0, t1):
        if t1 <= t0:
            return x0
        return x0 + (mins - t0) / (t1 - t0) * (x1 - x0)

    @staticmethod
    def _val_to_y(val, y0, y1, vmax):
        if vmax <= 0:
            return y1
        return y1 - (val / vmax) * (y1 - y0)

    def _draw_chart(self, cv, d, day):
        """在画布上画：午休底纹 + 网格 + 目标线 + 基准线 + 累计曲线 + 数据点"""
        x0, y0, x1, y1 = self._axes()
        logd = d.get("logs") or []
        total = d.get("total", TOTAL_WATER_ML)
        is_today = (day == dt.date.today())

        day_dt = dt.datetime.combine(day, dt.time.min)
        ws, we = work_window(day_dt)
        t0 = ws.hour * 60 + ws.minute
        t1 = we.hour * 60 + we.minute

        # 纵轴上限：目标值和实际值取大，留一点头部空间
        vmax = max(total, d.get("drunk", 0)) * 1.08

        # ---- 午休区间底纹（必须最先画，否则会盖住曲线）----
        ls, le = lunch_window(day_dt)
        lx0 = self._time_to_x(ls.hour * 60 + ls.minute, x0, x1, t0, t1)
        lx1 = self._time_to_x(le.hour * 60 + le.minute, x0, x1, t0, t1)
        if lx1 > lx0:
            cv.create_rectangle(lx0, y0, lx1, y1,
                                fill="#161B22", outline="")
            cv.create_text((lx0 + lx1) / 2, y0 + 10, text="午休",
                           fill=CHART_MUTED, font=("微软雅黑", 8))

        # ---- 横向网格 + 刻度（每 3 小时一条）----
        step = 180
        t = ((t0 + step - 1) // step) * step
        while t <= t1:
            x = self._time_to_x(t, x0, x1, t0, t1)
            cv.create_line(x, y0, x, y1, fill=CHART_GRID)
            cv.create_text(x, y1 + 14, text=f"{t // 60}:{t % 60:02d}",
                           fill=CHART_MUTED, font=("微软雅黑", 8))
            t += step

        # ---- 纵向网格 + 刻度（0 / 一半 / 目标）----
        for frac in (0.0, 0.5, 1.0):
            v = total * frac
            y = self._val_to_y(v, y0, y1, vmax)
            cv.create_line(x0, y, x1, y, fill=CHART_GRID)
            cv.create_text(x0 - 8, y, text=f"{int(v)}", anchor="e",
                           fill=CHART_MUTED, font=("微软雅黑", 8))

        # ---- 目标线（虚线）----
        y_goal = self._val_to_y(total, y0, y1, vmax)
        cv.create_line(x0, y_goal, x1, y_goal, fill=CHART_OK,
                       dash=(5, 3), width=1)

        # ---- 进度基准线：按有效工时（扣午休）线性推算该喝多少 ----
        eff_total = effective_total_min(day_dt)
        pts_base = []
        for mm in range(int(t0), int(t1) + 1, 10):
            hh, mi = divmod(mm, 60)
            tp = day_dt.replace(hour=hh, minute=mi, second=0, microsecond=0)
            el = effective_elapsed_min(tp, ws)
            pts_base.append((mm, min(total, el / eff_total * total)))
        # 午休段不画基准线（用两段断开表达）
        seg, segs = [], []
        for mm, v in pts_base:
            if ls.hour * 60 + ls.minute <= mm < le.hour * 60 + le.minute:
                if seg:
                    segs.append(seg)
                    seg = []
            else:
                seg.append((mm, v))
        if seg:
            segs.append(seg)

        for s in segs:
            if len(s) < 2:
                continue
            flat = []
            for mm, v in s:
                flat += [self._time_to_x(mm, x0, x1, t0, t1),
                         self._val_to_y(v, y0, y1, vmax)]
            cv.create_line(*flat, fill=CHART_MUTED, dash=(2, 3), width=1)

        # ---- 累计曲线：从 0 开始，按每笔记录累加 ----
        pts = [(t0, 0)]
        acc = 0
        for lg in logd:
            try:
                hh, mi = lg["time"].split(":")
                mm = int(hh) * 60 + int(mi)
            except Exception:
                continue
            acc += int(lg.get("amount", 0))
            pts.append((mm, acc))

        # 曲线延伸到「现在」（看历史天时延伸到下班）
        if is_today:
            now = dt.datetime.now()
            now_min = now.hour * 60 + now.minute
        else:
            now_min = t1
        if pts and now_min >= pts[-1][0]:
            pts.append((min(now_min, t1), acc))
        # 最后一个点也超出右边界的，夹住
        pts = [(min(mm, t1), v) for mm, v in pts]

        flat = []
        for mm, v in pts:
            flat += [self._time_to_x(mm, x0, x1, t0, t1),
                     self._val_to_y(v, y0, y1, vmax)]
        if len(flat) >= 4:
            # 填充：先铺一条闭合折线
            area = flat + [flat[-2], y1, flat[0], y1]
            cv.create_polygon(*area, fill=CHART_FILL, outline="")
            cv.create_line(*flat, fill=CHART_ACCENT, width=2.5,
                           capstyle="round", joinstyle="round")

        # ---- 数据点（每笔一个圆点）----
        acc = 0
        for lg in logd:
            try:
                hh, mi = lg["time"].split(":")
                mm = int(hh) * 60 + int(mi)
            except Exception:
                continue
            amt = int(lg.get("amount", 0))
            acc += amt
            px = self._time_to_x(min(mm, t1), x0, x1, t0, t1)
            py = self._val_to_y(acc, y0, y1, vmax)
            r = 4 if amt < 100 else 5
            cv.create_oval(px - r, py - r, px + r, py + r,
                           fill=CHART_BG, outline=CHART_ACCENT, width=2)
            self._points.append((px, py, lg["time"], amt, acc))

    def _hover(self, event):
        """鼠标靠近数据点时显示「时间 + 水量」提示"""
        cv = self._canvas
        pts = self._points
        if cv is None or not pts:
            return
        best = None
        bd = 18 * 18
        for px, py, tm, amt, acc in pts:
            dist = (px - event.x) ** 2 + (py - event.y) ** 2
            if dist < bd:
                bd = dist
                best = (px, py, tm, amt, acc)
        cv.delete("tip")
        if not best:
            return
        px, py, tm, amt, acc = best
        text = f"{tm}  +{amt} ml  (累计 {acc})"
        tx, ty = px, py - 26
        tid = cv.create_text(tx, ty, text=text, fill=CHART_FG,
                             font=("微软雅黑", 8), anchor="s")
        bx0, by0, bx1, by1 = cv.bbox(tid)
        box = cv.create_rectangle(bx0 - 6, by0 - 3, bx1 + 6, by1 + 3,
                                  fill=CHART_CARD, outline=CHART_CARD_HI)
        cv.tag_lower(box, tid)
        cv.addtag_withtag("tip", box)
        cv.addtag_withtag("tip", tid)
