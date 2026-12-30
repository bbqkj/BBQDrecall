# -*- coding: utf-8 -*-
"""sortFile · 设计系统

铁律（改之前先读一遍，改了就不「高级」了）：
  1. 背景三层靠**明度**分层，不靠描边：窗口底 → 卡片 → 下沉区
  2. 中性灰阶的 R/G/B 必须基本相等（差值 ≤2），否则会偏红/偏紫
     —— 校验脚本见 docs/COLOR.md，改完必跑
  3. 文字只有两级灰：主文 / 辅助。辅助必须小一号 + 降一档
  4. 主色克制：只用在「当前状态」和「主操作」，一个卡片最多一个实心按钮
  5. 间距只有 8 / 12 / 16 三档
  6. 圆角：卡片 12、控件 6、胶囊 15

旧版（tkinter）的色板是偏蓝的（#16181d 的 B 比 R 高 7），这里全部换成中性灰。
"""
from __future__ import annotations

# ---------------- 字号 ----------------
FS_H1 = 20      # 页面大标题
FS_H2 = 14      # 卡片标题
FS_BODY = 13    # 正文 / 控件
FS_SMALL = 11   # 说明文字

# ---------------- 间距（只有三档） ----------------
SP_S = 8
SP_M = 12
SP_L = 16

# ---------------- 圆角 ----------------
R_CARD = 12
R_CTRL = 6
R_PILL = 15

FONT = '"Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif'
FONT_MONO = '"Consolas", "Cascadia Mono", monospace'

# ---------------- 色板 ----------------
C = {
    # —— 三层背景（中性灰，明度递进）——
    "bg": "#1A1A1A",          # 窗口底
    "card": "#232323",        # 卡片 / 面板
    "sunken": "#2C2C2C",      # 输入框 / 下沉区
    "rail": "#141414",        # 左侧导航底（最深）
    "head": "#282828",        # 表头 / 分组标题底
    "logbg": "#0F0F0F",       # 日志区底（比窗口底更深）

    # —— 描边（中性）——
    "line": "#333333",
    "line2": "#454545",

    # —— 文字：只有两级 ——
    "fg": "#E8E8E8",          # 主文
    "fg2": "#9A9A9A",         # 辅助
    "fg3": "#6E6E6E",         # 极弱 / 占位

    # —— 主色（克制使用）——
    "accent": "#4C7DF0",
    "accent_dim": "#3A63C4",
    "accent_soft": "#26324A",  # 主色的极淡底（选中项背景）

    # —— 语义色（只在状态提示用）——
    "ok": "#4ADE9B",
    "warn": "#E0A13A",
    "danger": "#E0525F",

    # —— 实心按钮底（比语义色暗一档，保证白字可读）——
    "okbtn": "#2F7D58",
    "warnbtn": "#A4700F",
    "dangerbtn": "#A8394A",
    "infobtn": "#2F6BB5",

    # —— 交互（中性）——
    "hover": "#2F2F2F",
    "sel": "#2F5C8F",

    # —— 已删除项（功能二置灰）——
    "fade": "#5D5D5D",        # 文字置灰
    "fadebg": "#1D1D1D",      # 那一侧的底色
    "delmark": "#E0525F",     # 缩略图右上角的红 ✕（是删除按钮）
}

# 兼容旧引用
C["panel"] = C["card"]
C["soft"] = C["sunken"]
C["menu"] = C["card"]


# ============================================================
# 窗口背景透明度（第三十四轮）
# ============================================================
# 用户要的是「底板透出桌面，字和画面始终清晰」——这条界线全靠下面两个名单划清：
#
#   · BG_KEYS：**衬底**类颜色（窗口底 / 卡片 / 下沉区 / 导航底 / 表头 / 日志底 /
#     悬停 / 选中 / 分隔线）。滑块一动，只有它们按比例降 alpha；
#   · 其它一律不动：文字 fg/fg2/fg3、语义色 ok/warn/danger、主色 accent、
#     实心按钮底、以及所有图片/视频帧。
#
# 为什么不能直接改 `C` 里的值：`QColor(C['card'])` 在页面里到处都是（手动绘制），
# QColor 不认 `rgba(...)` 这种 CSS 写法，改了就崩。所以 `C` 永远保持原色（不透明），
# 带透明度的副本只在 `palette()` 里临时生成给 QSS 用；手动绘制想跟着透明，
# 用 `cq(key)` 拿 QColor。
ALPHA_MIN = 30      # 再淡下去窗口等于消失，认不出边界
ALPHA_MAX = 100
ALPHA_DEFAULT = 100

BG_KEYS = frozenset({
    "bg", "card", "panel", "menu", "sunken", "soft", "rail", "head", "logbg",
    "hover", "sel", "accent_soft", "fadebg", "line", "line2",
})

_alpha_pct = ALPHA_DEFAULT


def clamp_alpha(pct) -> int:
    """把任意输入夹到 30~100 的整数百分比（坏值给默认 100）。"""
    try:
        p = int(round(float(pct)))
    except (TypeError, ValueError):
        return ALPHA_DEFAULT
    return max(ALPHA_MIN, min(ALPHA_MAX, p))


def set_bg_alpha(pct) -> int:
    global _alpha_pct
    _alpha_pct = clamp_alpha(pct)
    return _alpha_pct


def bg_alpha() -> int:
    return _alpha_pct


def _rgba(hex_color: str, k: float) -> str:
    """`#RRGGBB` + 系数 → QSS 的 `rgba(r,g,b,NN%)`。

    ⚠️ 百分比必须**四舍五入到整数**：Qt 的 QSS 解析器虽然吃得下小数，
    但 45.0% / 45% 这种混着写会在不同 Qt 版本上有粗细差异；
    而且 `int(45.5)` 会截成 45（截断），这里显式 +0.5。
    """
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},{int(k * 100 + 0.5)}%)"


def palette(alpha=None) -> dict:
    """带当前透明度的色板副本（只把 BG_KEYS 换成 rgba）。

    100% 时直接返回原色板 —— 与改造前**逐字节相同**，不在满透明度时引入任何
    舍入差异（老截图/老用例才对得上）。
    """
    k = (bg_alpha() if alpha is None else clamp_alpha(alpha)) / 100.0
    if k >= 1.0:
        return dict(C)
    return {key: (_rgba(val, k) if key in BG_KEYS else val)
            for key, val in C.items()}


def cq(key: str):
    """手动绘制用的 QColor：衬底类跟着透明度走，其它色照旧。

    页面里 `painter.fillRect(r, QColor(C['card']))` 这种（QSS 管不到的自绘）
    换成 `painter.fillRect(r, cq('card'))`，才不会被一块不透明的补丁露馅。
    """
    from PySide6.QtGui import QColor
    col = QColor(C[key])
    if key in BG_KEYS:
        col.setAlpha(int(255 * bg_alpha() / 100.0 + 0.5))
    return col


def apply_alpha(pct=None, app=None) -> int:
    """设置透明度并**立刻重刷全局样式表**（标题栏滑块的唯一出口）。

    返回实际生效的百分比。样式表重解析一次约几毫秒，滑块连续拖动时
    由调用方（MainWindow）做节流，这里只负责「一次改到位」。
    """
    from PySide6.QtWidgets import QApplication
    p = set_bg_alpha(bg_alpha() if pct is None else pct)
    a = app or QApplication.instance()
    if a is not None:
        a.setStyleSheet(qss(p))
        # QSS 管不到的手绘控件（用 cq() 取色的那些）要重画一次才跟上
        for w in a.topLevelWidgets():
            try:
                if w.isVisible():
                    w.update()
            except RuntimeError:
                pass
    return p


# ---------------- 勾选框「蓝色底 + 深色 ✓」图标 ----------------
# 纯 QSS 画不出对勾（`::indicator:checked` 只能填色），必须给一张图。
# 用户要求：「选择框勾选目前是填充蓝色 加个黑√ 好看些」。
_CHECK_CACHE: str = ""


def check_icon_path() -> str:
    """生成（并缓存）勾选框选中态图标，返回可供 QSS `url()` 用的路径。

    深色 ✓ 落在主色蓝底上（对比清晰、符合用户「加个黑√」的要求）。
    只生成一次，写到系统临时目录；失败时返回空串（QSS 会退回纯色填充）。
    """
    global _CHECK_CACHE
    if _CHECK_CACHE:
        return _CHECK_CACHE
    try:
        import atexit
        import os
        import tempfile

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        dpr = 2
        size = 16 * dpr
        img = QImage(size, size, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        # 圆角底：主色蓝
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(C["accent"]))
        r = 3 * dpr
        p.drawRoundedRect(0, 0, size, size, r, r)
        # 深色对勾（近黑，比纯黑柔和一点）
        pen = QPen(QColor("#101010"))
        pen.setWidthF(2.4 * dpr)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.drawPolyline([
            QPointF(4.0 * dpr, 8.4 * dpr),
            QPointF(6.8 * dpr, 11.2 * dpr),
            QPointF(12.0 * dpr, 4.8 * dpr),
        ])
        p.end()
        img.setDevicePixelRatio(dpr)
        fd, path = tempfile.mkstemp(prefix="sortfile_check_", suffix=".png")
        os.close(fd)
        img.save(path, "PNG")
        _CHECK_CACHE = path.replace("\\", "/")
        atexit.register(lambda: os.path.exists(path) and os.remove(path))
    except Exception:
        _CHECK_CACHE = ""
    return _CHECK_CACHE


# ---------------- 下拉箭头 / 数字框增减箭头 ----------------
# QSS 画不出三角形（`::drop-down` 只能给色块），必须给图。
# 缺了这些图会造成两个视觉问题：
#   · QComboBox：`::drop-down` 被设成 `border:none` 后箭头整个消失，
#     下拉框右侧留一块空白，用户看不出「这里可以点开」。
#   · QSpinBox/QDoubleSpinBox：`::up-button`/`::down-button` 未定制，
#     Qt 在暗色主题下退回原生绘制 —— 灰底浅色，跟周围格格不入，
#     数字还被箭头挤掉一截。
# 统一用QPainter 画一次，缓存到临时目录。
_ARROW_UP_CACHE = ""
_ARROW_DOWN_CACHE = ""


def _triangle_png(path: str, color: str, up: bool) -> bool:
    """画一个实心三角箭头，写到 `path`，成功返回 True。"""
    try:
        import os

        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        dpr = 2
        w, h = 9 * dpr, 6 * dpr
        img = QImage(w, h, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(color))
        if up:
            pts = [QPointF(w / 2, 1.0), QPointF(w - 1.0, h - 1.0),
                   QPointF(1.0, h - 1.0)]
        else:
            pts = [QPointF(1.0, 1.0), QPointF(w - 1.0, 1.0),
                   QPointF(w / 2, h - 1.0)]
        p.drawPolygon(pts)
        p.end()
        img.setDevicePixelRatio(dpr)
        ok = img.save(path, "PNG")
        del QPen
        return bool(ok)
    except Exception:
        return False


def arrow_icon_paths() -> tuple[str, str]:
    """返回 (下拉箭头, 减号箭头) 的 PNG 路径；失败则为空串。"""
    global _ARROW_UP_CACHE, _ARROW_DOWN_CACHE
    if _ARROW_UP_CACHE and _ARROW_DOWN_CACHE:
        return _ARROW_DOWN_CACHE, _ARROW_UP_CACHE
    try:
        import atexit
        import os
        import tempfile

        fd1, p_down = tempfile.mkstemp(prefix="sortfile_arr_dn_", suffix=".png")
        fd2, p_up = tempfile.mkstemp(prefix="sortfile_arr_up_", suffix=".png")
        os.close(fd1)
        os.close(fd2)
        if not (_triangle_png(p_down, C["fg2"], up=False)
                and _triangle_png(p_up, C["fg2"], up=True)):
            return "", ""
        _ARROW_DOWN_CACHE = p_down.replace("\\", "/")
        _ARROW_UP_CACHE = p_up.replace("\\", "/")
        atexit.register(lambda: os.path.exists(p_down) and os.remove(p_down))
        atexit.register(lambda: os.path.exists(p_up) and os.remove(p_up))
    except Exception:
        return "", ""
    return _ARROW_DOWN_CACHE, _ARROW_UP_CACHE


def qss(alpha=None) -> str:
    """全局样式表。所有控件从这里取色，页面里禁止写死颜色。

    `alpha`：窗口背景透明度百分比（30~100，None = 用当前全局值）。
    ⚠️ 下面第一行的 `C = palette(alpha)` 是**故意遮蔽模块级 C** ——
    整段 f-string 里的 `C['...']` 都读这个局部副本，改造前是读模块级 C。
    这样「只在衬底色上降 alpha」这一件事只需要一个赋值，不用把 160 处
    `C['x']` 全改一遍。**别把这行删了或改成 global。**
    """
    C = palette(alpha)
    _ck = check_icon_path()
    _check_rule = f"image: url({_ck});" if _ck else ""
    _dn, _up = arrow_icon_paths()
    _arr_down = f"image: url({_dn});" if _dn else ""
    _arr_up = f"image: url({_up});" if _up else ""
    return f"""* {{
    font-family: {FONT};
    font-size: {FS_BODY}px;
    color: {C['fg']};
    outline: none;
}}

QWidget#Root, QWidget#Page {{ background: {C['bg']}; }}

/* ---------- 自绘标题栏（第十三轮）---------- */
/* 为什么是自绘的：PySide6 的原生标题栏是操作系统的非客户区，
   没有任何扩展点可以塞控件。用户要把「置顶」放进真标题栏，
   只能放弃原生标题栏自己做一条（见 ui/framewindow.py / ui/titlebar.py）。

   注意宽度/高度不在这里定 —— 由 titlebar.py 用 `setFixedHeight`
   和 `setFixedWidth` 控制。上一轮数字框的教训：QSS 里的尺寸会跟
   代码里的 setFixed* 打架，尺寸只留一个来源。这里只管配色。
   图标本身是 QPainter 现画的，所以没有任何 image: url(...)。 */
QWidget#TitleBar {{
    background: {C['rail']};
    border: none;
    border-bottom: 1px solid {C['line']};
}}
/* 三条按钮（自绘）：默认透明，hover/checked 由 paintEvent 上色 */
QWidget#TitleBar QPushButton {{
    background: transparent;
    border: none;
    padding: 0;
}}
QLabel#TitleAppName {{
    color: {C['fg']}; font-size: {FS_BODY}px; font-weight: 600;
}}
QLabel#TitleSub {{
    color: {C['fg3']}; font-size: {FS_SMALL}px;
}}
/* 标题栏里的状态标签（如「ffmpeg 就绪」）—— 用 ok 色，弱底 */
QLabel#TitleStatus {{
    color: {C['ok']};
    background: {C['card']};
    border: 1px solid {C['line']};
    border-radius: {R_PILL}px;
    font-size: {FS_SMALL}px;
    padding: 1px 9px;
}}

/* 标题栏里的文字动作按钮（建立索引 / 清空回收站 …）
   不能沿用上面那条「QPushButton 默认 padding: 0」—— 文字按钮要左右内边距。 */
QWidget#TitleBar QPushButton#TitleAction {{
    background: transparent;
    border: none;
    color: {C['fg2']};
    font-size: {FS_SMALL}px;
    padding: 0 10px;
}}
QWidget#TitleBar QPushButton#TitleAction:hover {{
    background: {C['hover']};
    color: {C['fg']};
}}
QWidget#TitleBar QPushButton#TitleAction:pressed {{
    background: {C['sunken']};
}}
QWidget#TitleBar QPushButton#TitleAction:disabled {{
    color: {C['fg3']};
    background: transparent;
}}

/* ---------- 顶部工具条（仅原生标题栏退路时出现）---------- */
/* 正常情况下走自绘标题栏，这条工具条不出现。
   只有 `SF_NATIVE_FRAME=1` 退回原生标题栏时，置顶按钮没地方放，
   才退回这里的临时方案（见 app.py 里 MainWindow.__init__ 的分支）。 */
QWidget#TopBar {{ background: {C['bg']}; border: none; }}
QLabel#TopBarTitle {{
    color: {C['fg3']}; font-size: {FS_SMALL}px;
    padding-left: {SP_S}px;
}}
/* 未置顶：普通描边小按钮；置顶：accent 底 + 白字，一眼能看出开着 */
QPushButton#PinBtn {{
    background: {C['card']};
    border: 1px solid {C['line2']};
    border-radius: {R_CTRL}px;
    color: {C['fg2']};
    font-size: {FS_SMALL}px;
    padding: 4px 10px;
}}
QPushButton#PinBtn:hover {{ border-color: {C['accent']}; color: {C['fg']}; }}
QPushButton#PinBtn:checked {{
    background: {C['accent']};
    border-color: {C['accent']};
    color: #FFFFFF;
    font-weight: 600;
}}

/* 卡片标题栏右侧的小图标按钮（第十八轮：结果区全屏）。
   图标本身是自绘的（ui/icons.py），这里只管底与边框。 */
QPushButton#CardIconBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {R_CTRL}px;
    padding: 0;
}}
QPushButton#CardIconBtn:hover {{
    background: {C['hover']};
    border-color: {C['line2']};
}}
QPushButton#CardIconBtn:checked {{
    background: {C['accent_soft']};
    border-color: {C['accent']};
}}

/* ---------- 左侧导航 ---------- */
QWidget#Rail {{ background: {C['rail']}; border: none; }}
QLabel#Brand {{
    color: {C['fg']}; font-size: 15px; font-weight: 600;
    padding: {SP_L}px {SP_L}px {SP_S}px {SP_L}px;
}}
QLabel#BrandSub {{
    color: {C['fg3']}; font-size: {FS_SMALL}px;
    padding: 0 {SP_L}px {SP_L}px {SP_L}px;
}}
QLabel#NavGroup {{
    color: {C['fg3']}; font-size: {FS_SMALL}px;
    padding: {SP_M}px {SP_L}px 4px {SP_L}px;
}}

/* ---------- 页面标题 ---------- */
QLabel#PageTitle {{ color: {C['fg']}; font-size: {FS_H1}px; font-weight: 600; }}
QLabel#PageSub {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}

/* ---------- 卡片 ---------- */
QFrame#Card {{
    background: {C['card']};
    border: 1px solid {C['line']};
    border-radius: {R_CARD}px;
}}
QLabel#CardTitle {{ color: {C['fg']}; font-size: {FS_H2}px; font-weight: 600; }}
QLabel#CardHint {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#FieldLabel {{ color: {C['fg']}; font-size: {FS_BODY}px; }}
QLabel#FieldHint {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#FieldHint[tone="ok"] {{ color: {C['ok']}; font-weight: 600; }}
QLabel#FieldHint[tone="off"] {{ color: {C['fg3']}; }}
/* 标题旁的 ? 帮助图标：圆形描边，鼠标悬停显示说明 tooltip */
QLabel#HelpIcon {{
    color: {C['fg2']};
    border: 1px solid {C['line2']};
    border-radius: 9px;
    font-size: {FS_SMALL}px;
    font-weight: 600;
    padding: 1px 6px;
    min-width: 6px;
}}
QLabel#HelpIcon:hover {{ color: {C['accent']}; border-color: {C['accent']};
    background: {C['hover']}; }}
/* tooltip：限宽 + 换行（用户第六轮：「没有换行导致太宽」） */
QToolTip {{
    color: {C['fg']};
    background: {C['card']};
    border: 1px solid {C['line2']};
    padding: 8px 10px;
    font-size: {FS_SMALL}px;
}}
QLabel#Mono {{ font-family: {FONT_MONO}; color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#Muted {{ color: {C['fg3']}; font-size: {FS_SMALL}px; }}
QLabel#Muted[tone="danger"] {{ color: {C['danger']}; }}

/* ---------- 空态 ---------- */
QFrame#EmptyBox {{
    background: {C['bg']};
    border: 1px dashed {C['line2']};
    border-radius: {R_CARD}px;
}}
QLabel#EmptyTitle {{ color: {C['fg']}; font-size: {FS_H2}px; font-weight: 600; }}
QLabel#EmptyHint {{ color: {C['fg3']}; font-size: {FS_SMALL}px; }}

/* ---------- 拖拽区 ---------- */
QFrame#DropArea {{
    background: {C['bg']};
    border: 1px dashed {C['line2']};
    border-radius: {R_CTRL}px;
}}
QFrame#DropArea[hot="true"] {{
    border-color: {C['accent']};
    background: {C['accent_soft']};
}}
QLabel#DropText {{ color: {C['fg2']}; font-size: {FS_BODY}px; }}

/* ---------- 按钮 ---------- */
QPushButton {{
    background: {C['sunken']};
    color: {C['fg']};
    border: 1px solid {C['line']};
    border-radius: {R_CTRL}px;
    padding: 7px 16px;
}}
QPushButton:hover {{ background: {C['hover']}; border-color: {C['line2']}; }}
QPushButton:pressed {{ background: {C['card']}; }}
QPushButton:disabled {{ color: {C['fg3']}; border-color: {C['line']}; }}
QPushButton:disabled:hover {{ background: {C['sunken']}; border-color: {C['line']}; }}

QPushButton#Primary {{
    background: {C['accent']}; border: 1px solid {C['accent']};
    color: #FFFFFF; font-weight: 600;
}}
QPushButton#Primary:hover {{ background: {C['accent_dim']}; border-color: {C['accent_dim']}; }}
QPushButton#Primary:disabled {{ background: {C['sunken']}; border-color: {C['line']}; color: {C['fg3']}; }}

QPushButton#Ok {{ background: {C['okbtn']}; border-color: {C['okbtn']}; color: #FFFFFF; font-weight: 600; }}
QPushButton#Warn {{ background: {C['warnbtn']}; border-color: {C['warnbtn']}; color: #FFFFFF; font-weight: 600; }}
QPushButton#Danger {{ background: {C['dangerbtn']}; border-color: {C['dangerbtn']}; color: #FFFFFF; font-weight: 600; }}

QPushButton#Ghost {{
    background: transparent; border: 1px solid {C['line']}; color: {C['fg2']};
}}
QPushButton#Ghost:hover {{ color: {C['fg']}; border-color: {C['line2']}; background: {C['hover']}; }}

QPushButton#Link {{
    background: transparent; border: none; color: {C['fg2']}; padding: 3px 6px;
}}
QPushButton#Link:hover {{ color: {C['accent']}; }}

/* 左导航项：选中态用主色竖条标记 */
QPushButton#NavItem {{
    background: transparent; border: none; border-radius: 0;
    color: {C['fg2']}; text-align: left;
    padding: 9px {SP_L}px; font-size: {FS_BODY}px;
}}
QPushButton#NavItem:hover {{ background: {C['card']}; color: {C['fg']}; }}
QPushButton#NavItem:checked {{
    background: {C['sunken']}; color: {C['fg']}; font-weight: 600;
    border-left: 3px solid {C['accent']}; padding-left: {SP_L - 3}px;
}}

/* ---------- 输入 ---------- */
QLineEdit, QPlainTextEdit, QTextEdit {{
    background: {C['sunken']}; border: 1px solid {C['line']};
    border-radius: {R_CTRL}px; padding: 6px 10px;
    color: {C['fg']}; selection-background-color: {C['accent_dim']};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {C['accent']}; }}
QLineEdit::placeholder {{ color: {C['fg3']}; }}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ color: {C['fg3']}; }}

QComboBox {{
    background: {C['sunken']}; border: 1px solid {C['line']};
    border-radius: {R_CTRL}px; padding: 6px 10px; color: {C['fg']}; min-width: 90px;
}}
QComboBox:hover {{ border-color: {C['line2']}; }}
QComboBox:focus {{ border-color: {C['accent']}; }}
QComboBox::drop-down {{
    border: none; width: 22px;
    subcontrol-origin: padding; subcontrol-position: center right;
}}
/* 没有这张图箭头会整个消失，`::drop-down` 只去掉边框后右边是块空白 */
QComboBox::down-arrow {{ {_arr_down} width: 9px; height: 6px; }}
QComboBox QAbstractItemView {{
    background: {C['card']}; border: 1px solid {C['line2']}; color: {C['fg']};
    selection-background-color: {C['accent_soft']}; selection-color: {C['fg']};
    outline: none; padding: 4px;
    /* 行高必须固定：不写的话 Qt 会按内容自适应，
       展开动画的每一帧都在重算高度 → 面板先出一个空框再被填满，
       视觉上就是「闪一下」（实测 26 项只画出 2 项）。*/
    min-height: 28px; max-height: 320px;
}}

/* ---------- 右键菜单 / 下拉菜单 ----------
   之前完全没写 QMenu 样式，Qt 在暗色窗口上会退回「浅底 + 浅字」或
   「系统色」，实测右键菜单文字几乎看不见。这里显式给全套：
   底 / 字 / 悬停 / 选中 / 禁用 / 分隔线 / 勾选位。*/
QMenu {{
    background: {C['card']};
    border: 1px solid {C['line2']};
    border-radius: {R_CTRL}px;
    padding: 5px;
    color: {C['fg']};
}}
QMenu::item {{
    background: transparent;
    color: {C['fg']};
    padding: 6px 22px 6px 14px;
    border-radius: 4px;
    min-width: 120px;
}}
QMenu::item:selected {{ background: {C['accent_soft']}; color: {C['fg']}; }}
QMenu::item:disabled {{ color: {C['fg3']}; }}
QMenu::separator {{
    height: 1px; background: {C['line']}; margin: 4px 8px;
}}
QMenu::icon {{ padding-left: 8px; }}
QMenu::indicator {{ width: 14px; height: 14px; margin-left: 6px; }}

/* 查询范围栏里的三个下拉：比普通下拉矮一点，一行放得下三组 */
QComboBox#ScopeCombo {{ padding: 4px 8px; min-width: 118px; max-width: 200px; }}

/* ---------- 磁盘空间面板 ---------- */
QLabel#DiskBadge {{
    background: {C['head']}; color: {C['fg']};
    font-family: {FONT_MONO}; font-size: {FS_SMALL}px; font-weight: 600;
    border: 1px solid {C['line']}; border-radius: {R_CTRL}px;
}}
QLabel#DiskName {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#DiskKind {{ color: {C['fg3']}; font-size: {FS_SMALL - 1}px; }}
QLabel#DiskLevel {{ font-size: {FS_SMALL}px; font-weight: 600; }}
QLabel#DiskNum {{ color: {C['fg2']}; font-family: {FONT_MONO}; font-size: {FS_SMALL - 1}px; }}
QFrame#DiskBar {{
    background: {C['sunken']}; border: none; border-radius: 4px;
}}
QFrame#DiskBarFill {{ background: {C['ok']}; border: none; border-radius: 4px; }}

/* ⚠️ padding 的右边距必须是 0 —— 这条踩过两次坑：
   ① min-width：QSS 的 min-width 会**撑破**页面的 setFixedWidth
      （样式表设的最小尺寸优先于代码设的固定宽度）。之前写了
      `min-width: 88px`，结果页面里 setFixedWidth(68) 的框真机实测
      仍是 120px，收窄完全失效。宽度一律由 widgets.make_spin 的
      SPIN_W / SPIN_W4 单一来源控制，QSS 不再插手。
   ② padding-right：**不要**在这里手动给箭头留位。Qt 自己会按
      ::up-button / ::down-button 的 subcontrol 宽度扣一次右侧空间；
      手动再写 `padding-right: 22px` 等于**双倍扣减** ——
      实测 68px 的框里lineEdit 只剩 17px，`0.82` 被截成 `0`。
      留 0 即可，文字区 = 框宽 - 左边距 - 箭头宽(19)。 */
QSpinBox, QDoubleSpinBox {{
    background: {C['sunken']}; border: 1px solid {C['line']};
    border-radius: {R_CTRL}px; padding: 5px 0px 5px 8px; color: {C['fg']};
}}
QSpinBox:focus, QDoubleSpinBox:focus {{ border-color: {C['accent']}; }}
QSpinBox:disabled, QDoubleSpinBox:disabled {{ color: {C['fg3']}; }}

/* 未定制时 Qt 在暗色主题下退回原生绘制（灰底浅色），必须显式给全套 */
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border; subcontrol-position: top right;
    width: 18px; height: 9px; margin: 1px 1px 0 0;
    background: {C['head']}; border: none; border-top-right-radius: {R_CTRL}px;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border; subcontrol-position: bottom right;
    width: 18px; height: 9px; margin: 0 1px 1px 0;
    background: {C['head']}; border: none; border-bottom-right-radius: {R_CTRL}px;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background: {C['hover']};
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    {_arr_up} width: 9px; height: 6px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    {_arr_down} width: 9px; height: 6px;
}}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled,
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {{
    opacity: 0.4;
}}

QCheckBox {{ color: {C['fg']}; spacing: 7px; }}
QCheckBox::indicator {{
    width: 15px; height: 15px; border: 1px solid {C['line2']};
    border-radius: 4px; background: {C['sunken']};
}}
QCheckBox::indicator:hover {{ border-color: {C['accent']}; }}
QCheckBox::indicator:checked {{
    background: {C['accent']}; border-color: {C['accent']};
    {_check_rule}
}}
QCheckBox:disabled {{ color: {C['fg3']}; }}
QCheckBox::indicator:disabled {{ border-color: {C['line']}; background: {C['bg']}; }}
QCheckBox::indicator:checked:disabled {{ background: {C['line2']}; border-color: {C['line2']}; }}

QRadioButton {{ color: {C['fg']}; spacing: 7px; }}
QRadioButton::indicator {{
    width: 14px; height: 14px; border-radius: 7px;
    border: 1px solid {C['line2']}; background: {C['sunken']};
}}
QRadioButton::indicator:checked {{ background: {C['accent']}; border-color: {C['accent']}; }}

/* ---------- 表格 / 树 / 列表 ---------- */
QTableView, QTreeView, QListView, QTreeWidget, QTableWidget {{
    background: {C['card']};
    alternate-background-color: {C['bg']};
    border: 1px solid {C['line']};
    border-radius: {R_CARD}px;
    outline: none;
    selection-background-color: {C['accent_soft']};
    selection-color: {C['fg']};
}}
QTableView::item, QTreeView::item, QListView::item {{ padding: 3px; border: none; }}
QTableView::item:hover, QTreeView::item:hover, QListView::item:hover {{ background: {C['hover']}; }}
QTableView::item:selected, QTreeView::item:selected, QListView::item:selected {{
    background: {C['accent_soft']}; color: {C['fg']};
}}
QHeaderView {{ background: {C['head']}; }}
QHeaderView::section {{
    background: {C['head']}; color: {C['fg2']}; font-size: {FS_SMALL}px;
    padding: 7px 10px; border: none;
    border-right: 1px solid {C['line']}; border-bottom: 1px solid {C['line']};
}}
QHeaderView::section:last {{ border-right: none; }}
QTableCornerButton::section {{ background: {C['head']}; border: none; }}
QTreeView::branch {{ background: transparent; }}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {C['line2']}; border-radius: 4px; min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: {C['fg3']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {C['line2']}; border-radius: 4px; min-width: 32px; }}
QScrollBar::handle:horizontal:hover {{ background: {C['fg3']}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}

/* ---------- 进度条 ---------- */
QProgressBar {{
    background: {C['sunken']}; border: none; border-radius: 3px;
    height: 6px; color: transparent;
}}
QProgressBar::chunk {{ background: {C['accent']}; border-radius: 3px; }}

/* ---------- 分隔线 ---------- */
QFrame#HLine {{ background: {C['line']}; max-height: 1px; border: none; }}
QFrame#VLine {{ background: {C['line']}; max-width: 1px; border: none; }}

/* ---------- 状态栏 ---------- */
QWidget#StatusBar {{ background: {C['card']}; border-top: 1px solid {C['line']}; }}
QLabel#StatusText {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#StatusAccent {{ color: {C['accent']}; font-size: {FS_SMALL}px; }}

/* ---------- 分段器 ---------- */
QPushButton#SegItem {{
    background: transparent; border: none; color: {C['fg2']};
    padding: 6px 14px; border-radius: {R_CTRL}px; font-size: {FS_BODY}px;
}}
QPushButton#SegItem:hover {{ color: {C['fg']}; background: {C['hover']}; }}
QPushButton#SegItem:checked {{ background: {C['accent']}; color: #FFFFFF; font-weight: 600; }}
QFrame#SegBox {{
    background: {C['sunken']}; border: 1px solid {C['line']};
    border-radius: {R_CTRL}px;
}}

/* ---------- 日志区 ---------- */
QPlainTextEdit#LogView {{
    background: {C['logbg']}; border: 1px solid {C['line']};
    border-radius: {R_CTRL}px;
    font-family: {FONT_MONO}; font-size: {FS_SMALL}px;
    color: {C['fg']}; padding: 6px 8px;
}}

/* 日志高度抓手：静止时只留一条细线，悬停才亮起主色 */
QWidget#LogGrip {{
    background: transparent;
    border-top: 1px solid {C['line']};
}}
QWidget#LogGrip:hover {{
    border-top: 2px solid {C['accent_dim']};
    background: {C['hover']};
}}

QToolTip {{
    background: {C['card']}; color: {C['fg']};
    border: 1px solid {C['line2']}; padding: 5px 8px; border-radius: 4px;
}}

QSplitter::handle {{ background: {C['line']}; }}
QSplitter::handle:hover {{ background: {C['accent_dim']}; }}

/* ---------- 标题栏 · 窗口透明度滑块（第三十四轮）---------- */
/* 4px 窄轨 + 12px 圆点，左半段走主色：和参考图一致，也不抢窗口按钮的视觉重量。
   ⚠️ 手柄要圆点必须靠 `margin` 上下各 -4px 把 12px 塞进 4px 轨道里，
   只设 width/height 会变成方块压在轨道上。 */
QSlider#AlphaSlider {{ background: transparent; }}
QSlider#AlphaSlider::groove:horizontal {{
    height: 4px; border-radius: 2px;
    background: {C['line2']};
}}
QSlider#AlphaSlider::sub-page:horizontal {{
    height: 4px; border-radius: 2px;
    background: {C['accent']};
}}
QSlider#AlphaSlider::handle:horizontal {{
    width: 12px; height: 12px; margin: -4px 0;
    border-radius: 6px; background: {C['fg']};
}}
QSlider#AlphaSlider::handle:horizontal:hover {{ background: #FFFFFF; }}
"""
