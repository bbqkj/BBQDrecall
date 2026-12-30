# -*- coding: utf-8 -*-
"""通用小工具。语义必须与旧版一致，别"顺手优化"。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .const import IMAGE_EXT, VIDEO_EXT  # noqa: F401  （供再导出）

_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ---------------- 路径 ----------------
def norm(p) -> str:
    """用于「是否同一文件」比较。"""
    return os.path.normcase(os.path.normpath(str(p)))


def norm_path(p) -> str:
    return norm(p)


def under_dir(path, d) -> bool:
    """path 是否在目录 d 之下（含相等）。"""
    try:
        p = Path(path).resolve()
        d = Path(d).resolve()
        return p == d or d in p.parents
    except (OSError, ValueError):
        return False


def dir_name(d) -> str:
    """取路径的最后一段作为显示名。"""
    try:
        return Path(str(d)).name or str(d)
    except (OSError, ValueError):
        return str(d)


def mid_elide(s: str, n: int) -> str:
    """中间省略：太长时保留头尾。"""
    s = str(s)
    if len(s) <= n:
        return s
    keep = max(4, (n - 1) // 2)
    return s[:keep] + "…" + s[-keep:]


# ---------------- 命名 ----------------
def safe_name(s: str) -> str:
    """把目录名 / 文件名清洗成合法前缀。"""
    s = _BAD_CHARS.sub("_", str(s))
    s = s.strip()
    s = s.strip(".")
    return s or "未命名"


def nat_key(s):
    """自然序：a2 < a10，大小写不敏感。"""
    out = []
    for t in re.split(r"(\d+)", str(s)):
        if not t:
            continue
        out.append((0, int(t), "") if t.isdigit() else (1, 0, t.casefold()))
    return out


def strip_own_prefix(name: str, prefix: str):
    """剥掉自家加的 `前缀_0001_` 序号。返回 (新名, 是否剥过)。

    只认自家格式，且必须还有剩余字符（不吞掉整个名字）。
    """
    if not prefix:
        return name, False
    m = re.match(rf"^{re.escape(prefix)}_\d{{1,5}}_", name)
    if m and len(m.group(0)) < len(name):
        return name[m.end():], True
    return name, False


# ---------------- 显示 ----------------
def human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    if n <= 0:
        return "0 B"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024.0
    return f"{n:.1f} PB"


def short_dur(sec) -> str:
    """秒 → **紧凑**时长：45s / 3m20s / 1h02m。

    为什么不用 `human_dur`：结果列表的「状态」列要塞两串（左右两侧各一个），
    「3 分 20 秒 / 3 分 25 秒」一列就撑爆了 —— 这里只留必要字符。
    """
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return "?"
    if sec < 0:
        return "?"
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def human_dur(sec) -> str:
    """秒 → 人读时长。"""
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return "?"
    if sec < 0:
        return "?"
    if sec < 60:
        return f"{sec:.0f} 秒"
    m, s = divmod(int(sec), 60)
    if m < 60:
        return f"{m} 分 {s} 秒" if s else f"{m} 分"
    h, m = divmod(m, 60)
    return f"{h} 小时 {m} 分" if m else f"{h} 小时"


def fmt_ts(ts) -> str:
    """时间戳 → 显示串。"""
    import time
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, ValueError, OverflowError):
        return ""


# ---------------- 按时间命名（移植自旧版 renameByTime.py） ----------------
def create_time(p) -> float:
    """文件**创建时间**（秒）；取不到退回修改时间。

    Windows 上 `st_ctime` 就是创建时间；Linux/macOS 上是 inode 变更时间，
    所以优先用 `st_birthtime`（macOS 有），再退 `st_ctime`，最后 `st_mtime`。
    """
    st = os.stat(p)
    birth = getattr(st, "st_birthtime", None)
    if birth and birth > 0:
        return float(birth)
    if st.st_ctime and st.st_ctime > 0:
        return float(st.st_ctime)
    return float(st.st_mtime)


def stamp_name(ts) -> str:
    """时间戳 → `26.9.9-232703`（年2位.月.日-时分秒）。

    刻意保留「月/日不补零」：这是旧版 renameByTime 的既有命名，
    换掉会让老用户手里的文件与新建的对不上。
    """
    import datetime as _dt
    dt = _dt.datetime.fromtimestamp(float(ts))
    return f"{dt.year % 100}.{dt.month}.{dt.day}-{dt.hour:02d}{dt.minute:02d}{dt.second:02d}"


# ---------------- 磁盘 ----------------
def list_drives() -> list:
    """列出本机所有「就绪」的磁盘：[(盘符根, 卷标, 类型名), ...]。

    Windows 走 GetLogicalDrives 位掩码（比遍历 A~Z 快，也不会把光驱/空读卡算进来）；
    其它平台退化到「A~Z 里存在的盘符」，保证这段代码在非 Windows 上不炸。
    """
    out = []
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            mask = k32.GetLogicalDrives()
            kind = {2: "可移动盘", 3: "本地磁盘", 4: "网络盘", 5: "光驱", 6: "内存盘"}
            for i, ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
                if not (mask >> i) & 1:
                    continue
                root = ch + ":\\"
                try:
                    buf = ctypes.create_unicode_buffer(261)
                    if not k32.GetVolumeInformationW(
                            ctypes.c_wchar_p(root), buf, 261,
                            None, None, None, None, 0):
                        continue
                    label = buf.value or ""
                    try:
                        t = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
                    except Exception:                      # noqa: BLE001
                        t = 0
                except Exception:                          # noqa: BLE001
                    continue
                out.append((root, label, kind.get(t, "")))
        except Exception:                                  # noqa: BLE001
            out = []
    if not out:                                   # 非 Windows / 位掩码不可用 → 退化扫描
        for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            root = ch + ":\\" if os.name == "nt" else "/"
            try:
                if os.path.exists(root):
                    out.append((root, "", "磁盘"))
            except Exception:                              # noqa: BLE001
                pass
    # 只留真的能量出容量的（光驱空、读卡器没插卡都会被 shutil 拒掉）
    ok = []
    for root, label, kind in out:
        try:
            shutil.disk_usage(root)
            ok.append((root, label, kind))
        except Exception:                                  # noqa: BLE001
            continue
    return ok


def disk_level(pct: float) -> tuple:
    """占用率 → (档位名, 语义色键)。阈值按「剩 10% 以内要告急」的直觉定。"""
    if pct >= 90:
        return "严重不足", "danger"
    if pct >= 80:
        return "偏满", "warn"
    if pct >= 60:
        return "正常", "accent"
    return "充足", "ok"


# ---------------- 文件操作 ----------------
def open_path(path) -> None:
    """用系统默认程序打开。"""
    p = str(path)
    if sys.platform.startswith("win"):
        os.startfile(p)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def reveal_path(path) -> None:
    """在资源管理器里定位文件（选中它）。"""
    p = str(path)
    if sys.platform.startswith("win"):
        if Path(p).is_dir():
            os.startfile(p)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["explorer", "/select,", p])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", p])
    else:
        subprocess.Popen(["xdg-open", str(Path(p).parent)])


def delete_to_bin(path, log_func=None, allow_permanent: bool = False) -> bool:
    """移入回收站（可还原）。

    用户第五轮明确要求「点击删除得移入回收站 不是直接删」：
    旧实现在 send2trash 缺失/异常时会**静默降级成永久删除**（shutil.rmtree /
    unlink），这就是「删了回收站都找不着」的根因 —— 不可逆的数据丢失。

    现在默认**只走回收站**，任何降级都视为失败并如实报错；确需永久删除时
    调用方必须显式传 `allow_permanent=True`。
    """
    p = Path(path)
    if not p.exists():
        return False
    try:
        import send2trash
        send2trash.send2trash(str(p))
        if log_func:
            log_func(f"已移入回收站：{p}")
        return True
    except ImportError:
        if log_func:
            log_func("未安装 send2trash，已取消删除（避免不可逆丢失，"
                     "请 pip install send2trash）")
    except Exception as e:
        if log_func:
            log_func(f"移入回收站失败（{e}），已取消删除（避免不可逆丢失）")
    if not allow_permanent:
        return False
    try:
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        return True
    except Exception as e:
        if log_func:
            log_func(f"删除失败：{p}（{e}）")
        return False


def file_size(path) -> int:
    """取文件字节数；取不到返回 0（目录/已删/无权限都走这里）。"""
    try:
        return int(os.path.getsize(str(path)))
    except (OSError, ValueError, TypeError):
        return 0


def size_text(path) -> str:
    """文件大小的显示串（附带「已删除」提示）。"""
    p = Path(str(path))
    if not p.exists():
        return "文件不存在"
    if p.is_dir():
        return "目录"
    return human_size(file_size(p))


# ---------------- QuickLook ----------------
# QuickLook 的语义（必须与旧版一致，用户是按这个手感用的）：
#   命令行 `QuickLook.exe <path>` 不是「打开新窗口」，而是**切换当前预览对象**；
#   对**同一个**文件再执行一次 = 关掉预览。所以不要加「已开就不开」的判断，
#   直接透传即可，重复调用天然就是切换/关闭。
_QUICKLOOK_CACHE: dict = {"exe": None, "warned": False}


def _find_quicklook():
    """找 QuickLook.exe。找不到返回 None。"""
    if _QUICKLOOK_CACHE["exe"] is not None:
        return _QUICKLOOK_CACHE["exe"]
    cands = []
    env = os.environ.get("QUICKLOOK_EXE")
    if env:
        cands.append(env)
    la = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    if la:
        cands += [
            os.path.join(la, "Programs", "QuickLook", "QuickLook.exe"),
            os.path.join(la, "QuickLook", "QuickLook.exe"),
            os.path.join(la, "Microsoft", "WindowsApps", "QuickLook.exe"),
        ]
    cands += [
        os.path.join(pf, "QuickLook", "QuickLook.exe"),
        os.path.join(pf86, "QuickLook", "QuickLook.exe"),
    ]
    for c in cands:
        try:
            if c and os.path.isfile(c):
                _QUICKLOOK_CACHE["exe"] = c
                return c
        except OSError:
            continue
    # 最后试 PATH
    w = shutil.which("QuickLook")
    if w:
        _QUICKLOOK_CACHE["exe"] = w
        return w
    _QUICKLOOK_CACHE["exe"] = ""
    return None


def quicklook_available() -> bool:
    return bool(_find_quicklook())


def quicklook_open(path, log_func=None) -> bool:
    """用 QuickLook 预览/切换/关闭某个文件。

    返回是否真的发起了调用。找不到 QuickLook 时只提示一次（旧版 `_ql_warned` 同款）。
    """
    exe = _find_quicklook()
    p = str(path)
    if not exe:
        if not _QUICKLOOK_CACHE["warned"]:
            _QUICKLOOK_CACHE["warned"] = True
            if log_func:
                log_func("没找到 QuickLook —— 装一个 QuickLook 才能用空格键式预览。"
                         "（或用「打开」走系统默认程序）")
        return False
    if not Path(p).exists():
        if log_func:
            log_func(f"文件不存在，无法预览：{p}")
        return False
    try:
        flags = 0
        if os.name == "nt":
            flags = 0x08000000          # CREATE_NO_WINDOW：别闪黑框
        subprocess.Popen([exe, p], creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:                                   # noqa: BLE001
        if log_func:
            log_func(f"调起 QuickLook 失败：{e}")
        return False
