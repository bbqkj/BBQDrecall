# -*- coding: utf-8 -*-
"""扫描提速（目录 mtime 缓存）的回归测试。

覆盖：等价性（缓存遍历 vs 普通遍历）、增/删/改名/新增子目录的检出、
「内容原地改写」的盲区 + full=True 兜底、以及清缓存后的行为。

用法：venv\\Scripts\\python.exe tools\\test_scan_cache.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config as cfgmod, db, ingest  # noqa: E402

FAILS = []
CHECKS = [0]


def ck(cond, msg, extra=None):
    CHECKS[0] += 1
    if not cond:
        FAILS.append(f"{msg}" + (f"   ← {extra}" if extra else ""))
        print(f"  ✗ {msg}" + (f"   {extra}" if extra else ""))
    else:
        print(f"  ✓ {msg}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="drecall_scan_"))
    root = tmp / "lib"
    root.mkdir()
    con = db.connect(tmp / "test.db")
    cfg = cfgmod.load()
    cfg["sources"] = [{"name": "t", "path": str(root), "enabled": True, "kind": "auto"}]
    cfg["ingest"]["video_enabled"] = True

    def mk(rel, n):
        # 每个文件给不同大小：避免 find_moved 把「同大小同修改时间」的新文件误认成
        # 别的文件改名而来（那是既有行为，不是本次改动，但会让断言不稳定）
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * n)
        return p

    try:
        print("① 首次扫描（空库）")
        mk("a.mp4", 101)
        mk("b.jpg", 202)
        mk("sub/c.mp4", 303)
        s1 = ingest.scan(con, cfg)
        ck(s1["new"] == 3, "首次登记 3 个新文件", s1)
        ck(s1["dirs_scanned"] == 2 and s1["dirs_skipped"] == 0,
           "首次两个目录都真枚举", s1)
        ck(s1["cached"] == 0, "首次没有走缓存的文件", s1)

        # 等价性：缓存遍历与普通遍历产出的文件集合必须完全一致
        # 注意：缓存命中的目录是**整目录一次交出**（第二个元素是 list[str]），
        # 不是单文件，所以要摊平后再比。
        def _flatten(gen):
            out = []
            for p, _k, c, _s in gen:
                if c:
                    out.extend(str(x) for x in p)     # 整目录的路径清单
                else:
                    out.append(str(p))
            return sorted(out)

        got_cached = _flatten(ingest.iter_media_cached(root, "auto", con, False, False))
        got_plain = sorted(str(p) for p, _k in ingest.iter_media(root, "auto", False))
        ck(got_cached == got_plain, "缓存遍历与普通遍历集合一致",
           f"cached={len(got_cached)} plain={len(got_plain)}")

        print("② 目录没变 → 全走缓存，不写库")
        t = time.time()
        s2 = ingest.scan(con, cfg)
        dt2 = time.time() - t
        ck(s2["new"] == 0 and s2["changed"] == 0 and s2["missing"] == 0,
           "第二次什么都没变", s2)
        ck(s2["cached"] == 3, "3 个文件全部走缓存（未逐个 stat）", s2)
        ck(s2["dirs_skipped"] == 2 and s2["dirs_scanned"] == 0,
           "两个目录都跳过", s2)
        ck(s2["dirs_seen"] == 2,
           "两个目录都真的 stat 到了（这是『可以跳过失效检测』的前提）", s2)
        print(f"     （第二次扫描 {dt2*1000:.1f}ms）")

        print("③ sub 里新增一个文件 → 只重扫 sub")
        time.sleep(0.02)
        mk("sub/d.jpg", 404)
        s3 = ingest.scan(con, cfg)
        ck(s3["new"] == 1, "认出 1 个新文件", s3)
        ck(s3["cached"] == 2, "根目录的 2 个文件仍走缓存", s3)
        ck(s3["dirs_skipped"] == 1 and s3["dirs_scanned"] == 1,
           "只有 sub 被重扫", s3)

        print("④ 删掉 b.jpg → 根目录重扫、标失效")
        os.remove(root / "b.jpg")
        s4 = ingest.scan(con, cfg)
        ck(s4["missing"] == 1, "认出 1 个失效文件", s4)

        print("⑤ sub/c.mp4 改名成 sub/e.mp4 → 认领为『移动』，不重编码")
        os.rename(root / "sub" / "c.mp4", root / "sub" / "e.mp4")
        s5 = ingest.scan(con, cfg)
        ck(s5["moved"] == 1 and s5["new"] == 0, "改名被认领为移动", s5)

        print("⑥ 原地改文件内容（目录 mtime 不变）→ 缓存扫描看不到，full=True 能看到")
        (root / "a.mp4").write_bytes(b"y" * 999)
        s6 = ingest.scan(con, cfg)
        ck(s6["changed"] == 0, "缓存扫描确实看不到原地改写（已知盲区）", s6)
        s7 = ingest.scan(con, cfg, full=True)
        ck(s7["changed"] == 1, "full=True 逐文件比对后认出来了", s7)

        print("⑦ 新建子目录 → 根目录 mtime 变、能被发现")
        (root / "newdir").mkdir()
        (root / "newdir" / "f.mp4").write_bytes(b"z" * 505)
        s8 = ingest.scan(con, cfg)
        ck(s8["new"] == 1, "新子目录里的文件被登记", s8)

        print("⑧ 整棵子目录被删 → 其下文件标失效、目录缓存行也被清")
        shutil.rmtree(root / "sub")
        s9 = ingest.scan(con, cfg)
        ck(s9["missing"] == 2, "sub 下 2 个文件标成失效", s9)
        ck(db.dir_get(con, str(root / "sub")) is None, "sub 的目录缓存行已清掉")

        print("⑨ 清空来源后（dir_forget）应能重新收录")
        db.dir_forget(con)
        con.execute("DELETE FROM files")
        con.commit()
        s10 = ingest.scan(con, cfg)
        # 此时磁盘上只剩 a.mp4 与 newdir/f.mp4（sub 已被删）
        ck(s10["new"] == 2, "缓存清掉后全部重新登记", s10)

        print("⑩ 来源根不可达（掉盘/改名）→ 该来源整体退出本轮，不误标失效")
        # cfgmod.sources(only_existing=True) 会先把不可达的来源过滤掉，所以掉盘时
        # 不会把整盘文件一次性标成失效（这是**掉盘保护**，不是本次改动引入的）。
        # 同时它也让「全命中就跳过失效检测」的 dirs_seen 兜底多了一层保险。
        os.rename(root, tmp / "lib_gone")
        s11 = ingest.scan(con, cfg)
        ck(s11["sources"] == 0, "不可达的来源被过滤，本轮不参与扫描", s11)
        ck(s11["missing"] == 0, "没有把整个来源误标失效", s11)
        os.rename(tmp / "lib_gone", root)

        print("⑪ 根恢复后 → 照常扫到，且不会因为上一轮没扫而报失效")
        s12 = ingest.scan(con, cfg)
        ck(s12["scanned"] == 2 and s12["missing"] == 0,
           "恢复后扫到 2 个文件、无误报失效", s12)

        print(f"\n断言 {CHECKS[0]} 项，失败 {len(FAILS)} 项")
        if FAILS:
            for f in FAILS:
                print("  ✗ " + f)
            print(f"\n临时目录保留供排查：{tmp}")
            return 1
        print("全部通过 ✅")
        return 0
    finally:
        con.close()
        if not FAILS:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
