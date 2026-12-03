# -*- coding: utf-8 -*-
"""
Amazon A+ 抓取工作台 —— Web 版
启动：python webapp.py        然后浏览器打开 http://127.0.0.1:8788
"""
import io
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import requests
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 打包成 exe 时复用系统里已下载的 Playwright 内核（必须在 playwright 被导入前设置）
if getattr(sys, "frozen", False) and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    _local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(_local) / "ms-playwright")

import scrape_aplus as sa  # noqa: E402
import exporter as exp  # noqa: E402
import product as prodmod  # noqa: E402
import pool as poolmod  # noqa: E402
import updater as UPD  # noqa: E402
import version as V  # noqa: E402
try:
    import videodl as vdl  # noqa: E402  商品视频（HLS -> MP4）
except Exception:                                          # pragma: no cover
    vdl = None

PORT = int(os.environ.get("APLUS_PORT", "8788"))
POOL_SIZE = int(os.environ.get("APLUS_POOL", "6"))

# HERE 在 exe 里指向解包临时目录（只读），可写数据一律放到 exe 旁边
BASE = UPD.app_dir()
WEB_OUT = BASE / "web_out"
WEB_OUT.mkdir(parents=True, exist_ok=True)
STATE_FILE = BASE / "profile_storage_state.json"
WEB_DIR = HERE / "web"

app = FastAPI(title=V.APP_NAME)
UPDATER = UPD.Updater()

# 预热浏览器池：6 个标签页共享一份登录态，抓取时 6 路并行
POOL = poolmod.BrowserPool(BASE, stealth_js=sa.STEALTH_JS,
                           stealth_args=list(sa.STEALTH_ARGS))

# ---------------------------------------------------------------- 任务管理

TASKS: dict = {}
TASKS_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()          # 并行抓取时 6 个线程会同时写日志


class Task:
    def __init__(self, tid, asins, domain, opts):
        self.id = tid
        self.asins = asins                 # [(sku, asin, domain_or_None), ...]
        self.domain = domain
        self.opts = opts
        self.logs: list = []
        self.status = "running"            # running / done / error / stopped
        self.progress = {"total": 0, "done": 0, "current": ""}
        self.results: list = []
        self.combined = None
        self.zipfile = None
        self.images_zip = None      # product_images.zip（商品主图包）
        self.videos_zip = None      # product_videos.zip（商品视频包）
        self.outdir: Path = WEB_OUT / tid
        self.started = time.time()
        self.finished = None               # 结束时刻（进度恢复用）
        self.stop_flag = False
        self.workers = 1
        self._q = queue.Queue()

    def log(self, msg=""):
        line = str(msg).rstrip()
        with _LOG_LOCK:
            self.logs.append(line)
            if len(self.logs) > 4000:
                del self.logs[:1000]
        self._q.put(line)

    def since(self, n):
        with _LOG_LOCK:
            return {"logs": list(self.logs[n:]), "next": len(self.logs)}


class LogWriter(io.TextIOBase):
    """把 scraper 内部的 print 也接进任务日志（并行模式下多线程会同时写）"""

    def __init__(self, task):
        self.task = task
        self.buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        with self._lock:
            self.buf += s
            lines = []
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                lines.append(line)
        for line in lines:
            self.task.log(line)
        return len(s)

    def flush(self):
        with self._lock:
            rest, self.buf = self.buf, ""
        if rest.strip():
            self.task.log(rest)


# ---------------------------------------------------------------- 入参解析

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$", re.I)
URL_RE = re.compile(
    r"amazon\.([a-z]{2,3}(?:\.[a-z]{2,3})?)/(?:[^/]*/)?"
    r"(?:dp|gp/product|product|dp/product)/([A-Z0-9]{10})", re.I)


def parse_inputs(text: str):
    """支持三种行格式（可混贴）：
      SKU<tab|空格|逗号>链接      -> SKU 记号（如 EK1499）
      链接                        -> 用 ASIN 当 SKU
      裸 ASIN
    返回 [(sku, asin, domain_or_None), ...], [无法识别的行]
    """
    items, bad = [], []
    for raw in text.strip().splitlines():
        line = raw.strip().strip('"\'')
        if not line:
            continue
        # 提取 URL / ASIN
        mu = URL_RE.search(line)
        if mu:
            domain, asin = mu.group(1).lower(), mu.group(2).upper()
        else:
            ma = None
            for tok in re.split(r"[\s,;]+", line):
                if ASIN_RE.match(tok):
                    ma = tok
                    break
            if not ma:
                bad.append(line)
                continue
            asin, domain = ma.upper(), None
        # SKU = 行内去掉 URL/ASIN 后剩下的第一个 token
        rest = URL_RE.sub(" ", line)
        rest = re.sub(rf"\b{re.escape(asin)}\b", " ", rest, flags=re.I)
        tokens = [t for t in re.split(r"[\s,;]+", rest) if t]
        sku = None
        if tokens:
            cand = tokens[0]
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-]{1,23}", cand) and not ASIN_RE.match(cand):
                sku = cand
        items.append((sku or asin, asin, domain))
    # 去重保序（按 ASIN）
    seen, out = set(), []
    for sku, a, d in items:
        if a in seen:
            continue
        seen.add(a)
        out.append((sku, a, d))
    return out, bad


# ---------------------------------------------------------------- 抓取流程

def _opts_common(o: dict):
    want = (o.get("want") or "all").lower()
    if want not in ("all", "product", "aplus"):
        want = "all"
    mode = (o.get("aplusMode") or "auto").lower()
    if mode not in sa.APLUS_MODES:
        mode = "auto"
    return want, mode


def _write_mobile_error(out_root: Path, sku: str, err: str):
    """把移动端失败原因写进 desktop/content.json，供合集表格显示

    err 为空表示移动端已抓成功（清掉旧记录）。
    """
    p = out_root / sku / "desktop" / "content.json"
    if not p.exists():
        return
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if err:
            d["mobile_error"] = err.strip()[:300]
        else:
            d.pop("mobile_error", None)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _collect_mobile_pages(pages, desktop_n: int, mobile_n: int) -> list:
    """从预热好的标签页里挑出移动端的几个。

    预热时把它们开在 `?language=en_US&_aplus_mobile=1`，先用这个标记认；
    认不全（例如某个通道启动晚、标签页已经被别人导航过）就按位置补 ——
    移动端标签页是在桌面端之后创建的，`ctx.pages` 的顺序与之基本一致。

    按位置补是**有风险**的：铺位错了会把桌面标签页当移动端用。这里对补位
    的标签页再验一次 UA，不是 Mobile 就不收 —— 宁可少一路，也不能拿桌面
    标签页冒充移动端（那会让移动端产物和桌面端一模一样）。
    """
    mob = []
    for pg in pages:
        try:
            if "_aplus_mobile=1" in (pg.url or ""):
                mob.append(pg)
        except Exception:
            continue
    if len(mob) < mobile_n and desktop_n >= 0:
        for pg in pages[desktop_n:desktop_n + mobile_n]:
            if pg in mob:
                continue
            try:
                ua = pg.evaluate("() => navigator.userAgent") or ""
            except Exception:
                continue
            if "Mobile" in ua:
                mob.append(pg)
    return mob[:mobile_n]


def _acquire_mobile(slot: int, locks) -> int:
    """借一个空闲的移动端标签页锁：优先按 slot 取，全忙就阻塞等最靠前的一个"""
    n = len(locks)
    start = slot % n
    for k in range(n):
        i = (start + k) % n
        if locks[i].acquire(blocking=False):
            return i
    i = start
    locks[i].acquire()
    return i


def _scrape_item(task, o, out_root, sku, asin, dom, want, mode,
                 factory=None, state_file=None, page=None, browser=None, tag="",
                 mobile_pages=None, mobile_locks=None, slot=0):
    """抓一个 SKU（含 desktop / mobile 决策），返回结果 entry。

    页面来源：
      page         —— 复用预热池里已开好的桌面标签页（池化模式）
      mobile_pages —— 预热时开好的移动端标签页（**同一个持久 context**，
                      窗口里可见、与桌面端共享登录态；逐个借出，WAL 式加锁）
      browser      —— CDP 连上的浏览器，移动端没有可用标签页时临时开 context
      factory      —— 非池化模式（自己新建 context）
    """
    pre = f"    {tag}" if tag else "    "
    vps = ["desktop"] if want == "product" else (
        ["desktop", "mobile"] if (o.get("both") or mode == "premium") else ["desktop"])

    entry = {"sku": sku, "asin": asin, "domain": dom, "viewports": {}, "ok": False,
             "premium": False, "kind": "", "evidence": [], "product": None, "note": ""}

    # 用下标循环：判定为普通 A+ 后 vps 会被就地移除 mobile
    i = 0
    while i < len(vps):
        if task.stop_flag:
            break
        vp = vps[i]
        data, err = None, None

        # 移动端：从预热好的移动标签页池里借一个（同一 context，带登录态）。
        # UA / 视口覆盖绑定在**当前这条连接**上，所以每次借出都要重设一次。
        # 设不上就**不能**继续：那会拿桌面 DOM 冒充移动端，产物与桌面端完全一样，
        # 正是「移动端图片像素跟桌面端一样」的来源。
        mob_page, mob_idx = None, None
        if vp == "mobile" and mobile_pages and mobile_locks:
            mob_idx = _acquire_mobile(slot, mobile_locks)
            mob_page = mobile_pages[mob_idx % len(mobile_pages)]
            ok_emu = sa.apply_mobile_emulation(
                mob_page, log=lambda m: print(f"{pre}{m}")) is not None
            if not ok_emu:
                print(f"{pre}[warn] 移动端仿真设置失败，改用临时移动上下文")
                mob_page = None      # 退回 browser.new_context(is_mobile=True)

        def _drop_mobile():
            nonlocal mob_idx
            if mob_idx is not None:
                try:
                    mobile_locks[mob_idx].release()
                except Exception:
                    pass
                mob_idx = None

        attempts = int(o.get("retry", 2)) + 1
        for attempt in range(attempts):
            if task.stop_flag:
                break
            try:
                if vp == "mobile" and mob_page is not None:
                    pool_page, pool_browser = mob_page, None
                else:
                    pool_page = page if (page is not None and vp == "desktop") else None
                    pool_browser = browser if pool_page is None else None
                # 池化时登录态由共享 profile 维持；只有「非池化的桌面端」
                # 才需要落盘 storage_state。移动端一律不写，避免把移动
                # 会话的 cookie 覆盖回桌面登录态文件。
                sf = (str(state_file) if (state_file and pool_page is None
                                          and vp == "desktop") else None)
                data = sa.fetch_one(
                    factory, asin, dom, vp, True, out_root,
                    o.get("downloadImages", False),
                    o.get("includeBrandStory", False),
                    o.get("render", True),
                    o.get("screenshot", False),
                    int(o.get("hires", 0) or 0),
                    folder=sku, state_file=sf,
                    mode=mode, want=want,
                    page=pool_page, browser=pool_browser,
                    download_product_images=bool(o.get("downloadProductImages")),
                    download_videos=bool(o.get("downloadVideos")),
                    video_quality=int(o.get("videoQuality", 1080) or 1080),
                    merge_videos=bool(o.get("mergeVideos")))
                err = None
                break
            except Exception as e:
                err = e
                if attempt < attempts - 1:
                    w = float(o.get("delay", 6)) * (attempt + 1)
                    print(f"{pre}[重试 {attempt+1}/{attempts-1}] {e} -> {w:.0f}s")
                    for _ in range(int(w)):
                        if task.stop_flag:
                            break
                        time.sleep(1)

        if data is None:
            entry["note"] = str(err)
            print(f"{pre}[失败] {err}")
            # 移动端失败要留痕：合集表格里直接显示「未抓 · 被拦截/超时」，
            # 否则只看到一个「未抓」，无从判断是拦了还是解析失败
            if vp == "mobile":
                entry["viewports"][vp] = {"failed": True, "error": str(err or "")}
                _write_mobile_error(out_root, sku, str(err or ""))
            _drop_mobile()
            i += 1
            continue

        entry["ok"] = True
        entry["premium"] = data.get("is_premium_candidate", False)
        entry["kind"] = data.get("aplus_kind", "")
        entry["evidence"] = data.get("premium_evidence") or []

        prod = data.get("product")
        if prod:
            entry["product"] = {
                "title": (prod.get("title") or "")[:120],
                "bullets": len(prod.get("bullets") or []),
                "images": len(prod.get("images") or []),
                "videos": len(prod.get("videos") or []),
                "highlights": bool(prod.get("highlights")),
                "category": prod.get("category") or "",
                "nodeId": prod.get("nodeId") or "",
                "brand": prod.get("brand") or "",
                "price": prod.get("price") or "",
                "rating": prod.get("rating") or "",
                "reviews": prod.get("reviews") or "",
                "bulletsSource": prod.get("bulletsSource") or "",
                "gotImages": prod.get("downloaded_images", 0),
                "video": prod.get("download_videos") or {},
                "miss": prodmod.missing_fields(prod),
            }

        if data.get("product_only"):
            # 只抓商品信息：没有 A+ 结果，直接收工
            entry["kind"] = "none"
            entry["ok"] = bool(prod and not prodmod.missing_fields(prod))
            if not entry["ok"]:
                entry["note"] = "商品信息不全：" + \
                    "、".join(prodmod.missing_fields(prod or {}))
            _drop_mobile()
            i += 1
            continue

        entry["viewports"][vp] = {
            "has": data.get("has_aplus"),
            "modules": data.get("module_count"),
            "images": data.get("image_count"),
            "maxw": data.get("max_image_width"),
            "skipped": data.get("mobile_skipped", False),
        }
        if vp == "mobile" and data.get("has_aplus"):
            _write_mobile_error(out_root, sku, "")      # 抓到了，清掉上次的失败记录
        print(f"{pre}-> {vp}: has={data.get('has_aplus')} "
              f"模块={data.get('module_count')} 图={data.get('image_count')} "
              f"{'高级A+' if data.get('is_premium_candidate') else '普通A+'} "
              f"最大宽={data.get('max_image_width')}")
        print(f"{pre}   判定依据：{'；'.join(data.get('premium_evidence') or []) or '—'}")

        # 普通 A+ 没有独立移动端版本 —— 移除 mobile 并把原因写回 content.json，
        # 否则合集里看不出「移动端为什么缺失」；
        # 反过来，auto 模式判定为高级 A+ 时即使没勾「桌面+移动」也要补抓移动端，
        # 否则那一批 SKU 会莫名其妙全是「未抓」。
        want_mobile = (mode == "premium") or (
            mode == "auto" and (data.get("is_premium_candidate") or o.get("forceMobile")))
        if vp == "desktop" and want_mobile and "mobile" not in vps and want == "all":
            vps.append("mobile")
        if vp == "desktop" and "mobile" in vps and not want_mobile:
            vps.remove("mobile")
            entry["viewports"]["mobile"] = {"skipped": True}
            note = ("普通 A+ 无独立移动端版本：移动端与桌面端内容一致"
                    "（同一套 970 模块等比缩放），已跳过。"
                    "需要时把「A+ 模式」选为「强制高级 A+（桌面+移动端）」重抓。")
            data["mobile_skipped"] = True
            data["mobile_note"] = note
            try:
                (out_root / sku / "desktop" / "content.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            print(f"{pre}[跳过移动端] {note}")
        _drop_mobile()
        i += 1

    return entry


def _run_task_serial(task, want, mode):
    """没预热浏览器时的串行路径（兼容 userDataDir / storage_state 等老参数）"""
    import contextlib
    from playwright.sync_api import sync_playwright

    o = task.opts
    out_root = task.outdir
    out_root.mkdir(parents=True, exist_ok=True)
    items = [(sku, a, d or task.domain) for sku, a, d in task.asins]

    lw = LogWriter(task)
    results = []
    try:
        with contextlib.redirect_stdout(lw), contextlib.redirect_stderr(lw):
            state_file = STATE_FILE
            use_state = bool(o.get("persist", True)) and state_file.exists()
            print(f"[启动] 共 {len(items)} 个 SKU · 站点 {task.domain}")
            print(f"[模式] 单线程串行（建议先点「预热浏览器」再抓，更快也不容易被拦）")
            print(f"[登录态] {'复用上次的 cookies（验证码概率更低）' if use_state else '首次运行，结束后自动记住'}")
            _lcn, _lcv = sa.lang_cookie(task.domain)
            print(f"[语言] 已锁定英文（{_lcn}={_lcv}），页面若返回阿语会自动切回")

            launch_kwargs = {
                "headless": not o.get("headed", False),
                "args": list(sa.STEALTH_ARGS),
            }
            if o.get("proxy"):
                launch_kwargs["proxy"] = {"server": o["proxy"]}

            with sync_playwright() as p:
                ctx_root = None
                browser = None
                if o.get("userDataDir"):
                    ctx_root, _compat = sa.launch_persistent_with_fallback(
                        p, o["userDataDir"],
                        dict(user_agent=random.choice(sa.UA_DESKTOP_POOL),
                             viewport={"width": 1440, "height": 2400}, **launch_kwargs))
                    if _compat:
                        print("[兼容] 已启用 --no-sandbox（本机沙箱无法初始化）")

                    def factory(vp):
                        return ctx_root
                else:
                    browser, _compat = sa.launch_browser_with_fallback(p, launch_kwargs)
                    if _compat:
                        print("[兼容] 已启用 --no-sandbox（本机沙箱无法初始化）")

                    def factory(vp):
                        kw = {}
                        if use_state:
                            kw["storage_state"] = str(state_file)
                        if vp == "mobile":
                            kw.update(user_agent=sa.UA_MOBILE,
                                      viewport={"width": 390, "height": 844},
                                      device_scale_factor=3,
                                      is_mobile=True, has_touch=True, locale="en-US",
                                      extra_http_headers=sa.LANG_HEADERS)
                        else:
                            kw.update(user_agent=random.choice(sa.UA_DESKTOP_POOL),
                                      viewport={"width": 1440, "height": 2400},
                                      locale="en-US",
                                      extra_http_headers=sa.LANG_HEADERS)
                        return browser.new_context(**kw)

                try:
                    for idx, (sku, asin, dom) in enumerate(items):
                        if task.stop_flag:
                            break
                        task.progress["current"] = f"{sku}({asin})"
                        print(f"\n[{idx+1}/{len(items)}] {sku} = {asin} @ {dom}"
                              f"  [{want} · 模式 {mode}]")
                        entry = _scrape_item(
                            task, o, out_root, sku, asin, dom, want, mode,
                            factory=factory,
                            state_file=state_file if o.get("persist", True) else None)
                        results.append(entry)
                        task.results = list(results)
                        task.progress["done"] = idx + 1
                        if idx < len(items) - 1 and not task.stop_flag:
                            d = float(o.get("delay", 6)) + random.uniform(0, 3)
                            for _ in range(int(d)):
                                if task.stop_flag:
                                    break
                                time.sleep(1)
                finally:
                    try:
                        if ctx_root is not None:
                            ctx_root.close()
                        if browser is not None:
                            browser.close()
                    except Exception:
                        pass
    except Exception as e:
        task.log(f"[致命错误] {e}")
        task.log(traceback.format_exc())
        task.status = "error"
    finally:
        lw.flush()
        if task.status == "running":
            task.status = "stopped" if task.stop_flag else "done"
        task.log(f"[结束] 状态={task.status} 用时={time.time()-task.started:.0f}s")


def _run_task_pool(task, want, mode, workers):
    """预热池路径：workers 个线程各自连 CDP，各用一个预热好的标签页"""
    import contextlib
    from playwright.sync_api import sync_playwright

    o = task.opts
    out_root = task.outdir
    out_root.mkdir(parents=True, exist_ok=True)
    items = [(sku, a, d or task.domain) for sku, a, d in task.asins]
    cdp = POOL.cdp_url

    lw = LogWriter(task)
    results = []
    rlock = threading.Lock()
    job_q: "queue.Queue" = queue.Queue()
    for it in items:
        job_q.put(it)
    done_stat = {"n": 0}
    clock = threading.Lock()

    # 移动端标签页：预热时就在**同一个持久 context** 里开好了（窗口里能看到）。
    # 抓取时按需借出并加锁 —— 同一个标签页同一时刻只能被一个线程导航，
    # 否则 Playwright 的并发导航会串页。
    mob_n = int(POOL.status().get("mobile_ready") or 0)
    desk_n = int(POOL.status().get("size") or workers)
    MOB_LOCKS = [threading.Lock() for _ in range(mob_n)]

    def worker(slot):
        try:
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(cdp)
                contexts = browser.contexts
                ctx = contexts[0] if contexts else browser.new_context()
                pages = list(ctx.pages)
                mob_pages = _collect_mobile_pages(pages, desk_n, mob_n)
                # 桌面通道只从「非移动端」标签页里取，避免桌面标签页没开够时
                # 抢到一个 390 宽的移动端标签页去抓桌面内容
                desk_pages = [pg for pg in pages if pg not in mob_pages]
                page = desk_pages[slot] if slot < len(desk_pages) else ctx.new_page()

                if mob_n and len(mob_pages) < mob_n:
                    print(f"[#{slot+1}] [warn] 只找到 {len(mob_pages)}/{mob_n} 个"
                          f"移动端标签页，缺的会在抓取时临时开上下文")
                print(f"[#{slot+1}] 已接入预热标签页"
                      + (f"（移动端可借 {len(mob_pages)} 路）" if mob_pages else ""))
                while not task.stop_flag:
                    try:
                        sku, asin, dom = job_q.get_nowait()
                    except queue.Empty:
                        break
                    with clock:
                        done_stat["n"] += 1
                        n = done_stat["n"]
                    task.progress["current"] = f"#{slot+1} {sku}"
                    print(f"\n[{n}/{len(items)}] #{slot+1} {sku} = {asin} @ {dom}"
                          f"  [{want} · 模式 {mode}]")
                    entry = _scrape_item(task, o, out_root, sku, asin, dom, want, mode,
                                         page=page, browser=browser,
                                         tag=f"#{slot+1} ",
                                         mobile_pages=mob_pages, mobile_locks=MOB_LOCKS,
                                         slot=slot)
                    with rlock:
                        results.append(entry)
                        task.results = list(results)
                        task.progress["done"] = len(results)
                    if not task.stop_flag:
                        # 6 路并行时把每条之间的等待摊薄
                        d = float(o.get("delay", 6)) / max(1, workers) + random.uniform(0, 1.2)
                        for _ in range(int(d)):
                            if task.stop_flag:
                                break
                            time.sleep(1)
        except Exception as e:
            print(f"#{slot+1} [错误] 标签页接入失败：{e}")

    try:
        with contextlib.redirect_stdout(lw), contextlib.redirect_stderr(lw):
            print(f"[启动] 共 {len(items)} 个 SKU · 站点 {task.domain}")
            print(f"[模式] {workers} 路并行（复用预热好的标签页，共享同一份登录态）")
            _lcn, _lcv = sa.lang_cookie(task.domain)
            print(f"[语言] 已锁定英文（{_lcn}={_lcv}），页面若返回阿语会自动切回")
            threads = [threading.Thread(target=worker, args=(i,), daemon=True)
                       for i in range(workers)]
            for t in threads:
                t.start()

            # 看门狗：Playwright 的同步调用没有超时，6 路并行时一旦某个 CDP
            # 会话卡住，整批会永久停在中途（历史事故：17 个 SKU 停在 9/17 = 53%）。
            # 这里按「done 是否还在增长」判断停滞，超时就把任务判失败并重建浏览器，
            # 让界面能明确报错，而不是一直挂着。
            stall_sec = int(o.get("stallTimeout", 300) or 0)
            last_done, last_move = -1, time.time()
            stalled = False
            while any(t.is_alive() for t in threads):
                for t in threads:
                    if t.is_alive():
                        t.join(timeout=5)
                        break
                d = task.progress.get("done", 0)
                if d != last_done:
                    last_done, last_move = d, time.time()
                elif stall_sec and (time.time() - last_move) > stall_sec:
                    stalled = True
                    dur = (f"{stall_sec // 60} 分钟" if stall_sec >= 60
                           else f"{stall_sec} 秒")
                    print(f"[看门狗] {dur}没有任何进展"
                          f"（已完成 {d}/{len(items)}），判定浏览器调用挂起，终止本批")
                    print("[看门狗] 已完成 SKU 的产物都已落盘；浏览器将自动重建，"
                          "重新预热后可只跑剩余 SKU")
                    task.stop_flag = True
                    task.status = "error"
                    break

            if stalled:
                # 卡死的 Playwright 连接会一直占着标签页，必须重建浏览器
                try:
                    POOL.close()
                    print("[看门狗] 浏览器已关闭，请重新点「预热浏览器」后再跑")
                except Exception as e:
                    print(f"[看门狗] 关闭浏览器失败：{e}")
                for t in threads:
                    t.join(timeout=3)
    except Exception as e:
        task.log(f"[致命错误] {e}")
        task.log(traceback.format_exc())
        task.status = "error"


def run_task(task: Task):
    """入口：预热了就并行，没预热就串行"""
    o = task.opts
    want, mode = _opts_common(o)
    out_root = task.outdir
    out_root.mkdir(parents=True, exist_ok=True)
    items = [(sku, a, d or task.domain) for sku, a, d in task.asins]
    task.progress = {"total": len(items), "done": 0, "current": ""}

    psize = int(POOL.status().get("size") or 0)
    if POOL.is_ready() and psize:
        want_workers = int(o.get("workers") or psize)
        workers = max(1, min(psize, want_workers, len(items) or 1))
        task.workers = workers
        _run_task_pool(task, want, mode, workers)
    else:
        task.workers = 1
        _run_task_serial(task, want, mode)

    task.log(f"[用时] {time.time()-task.started:.0f}s")
    if task.status == "running":
        task.status = "stopped" if task.stop_flag else "done"

    # 抓完统一产出：合集 HTML + 图片包（A+ 模式才有）
    if not task.stop_flag and want != "product":
        lw = LogWriter(task)
        import contextlib
        with contextlib.redirect_stdout(lw), contextlib.redirect_stderr(lw):
            if o.get("buildCombined", True):
                print("\n[合并] 正在按 SKU 分节生成合集 ...")
                try:
                    cp = sa.build_combined_html(out_root, items, task.domain)
                    task.combined = cp.relative_to(WEB_OUT).as_posix()
                    print(f"[完成] 合集 -> {cp}（{cp.stat().st_size // 1024} KB）")
                except Exception as e:
                    print(f"[warn] 合并失败 -> {e}")
                    traceback.print_exc(file=lw)
            if o.get("packageImages", True):
                print("[打包] 正在压缩 A+ 图片 ...")
                try:
                    zpath = out_root / "aplus_images.zip"
                    res = sa.package_images(out_root, items, zpath,
                                            ctx=None, download_missing=False)
                    if res.get("empty"):
                        print("[打包] 没有可打包的图片（未勾选「下载图片」或无 A+）")
                    else:
                        task.zipfile = zpath.relative_to(WEB_OUT).as_posix()
                        print(f"[完成] 图片压缩包 -> {zpath}（{res['count']} 张）")
                except Exception as e:
                    print(f"[warn] 打包失败 -> {e}")
                    traceback.print_exc(file=lw)
        lw.flush()

    # 商品主图 / 商品视频打包（与 want 无关，只要勾了下载就打包）
    if not task.stop_flag and (o.get("packageProductImages") or o.get("packageProductVideos")):
        if vdl is None:
            task.log("[warn] 视频/图片打包模块不可用，跳过")
        else:
            lw = LogWriter(task)
            import contextlib
            with contextlib.redirect_stdout(lw), contextlib.redirect_stderr(lw):
                if o.get("packageProductImages"):
                    print("\n[打包] 正在压缩商品主图 ...")
                    try:
                        zpath = out_root / "product_images.zip"
                        res = vdl.package_product_images(out_root, items, zpath)
                        if res.get("empty"):
                            print("[打包] 没有可打包的主图（未勾选「下载主图」或该商品无主图）")
                        else:
                            task.images_zip = zpath.relative_to(WEB_OUT).as_posix()
                            print(f"[完成] 主图压缩包 -> {zpath}"
                                  f"（{res['count']} 张 / {res['skus']} 个 SKU / "
                                  f"{res['bytes'] // 1048576} MB）")
                    except Exception as e:
                        print(f"[warn] 主图打包失败 -> {e}")
                        traceback.print_exc(file=lw)
                if o.get("packageProductVideos"):
                    print("[打包] 正在压缩商品视频 ...")
                    try:
                        zpath = out_root / "product_videos.zip"
                        res = vdl.package_videos(out_root, items, zpath)
                        if res.get("empty"):
                            print("[打包] 没有可打包的视频（未勾选「下载视频」或该商品无视频）")
                        else:
                            task.videos_zip = zpath.relative_to(WEB_OUT).as_posix()
                            print(f"[完成] 视频压缩包 -> {zpath}"
                                  f"（{res['count']} 个 / {res['skus']} 个 SKU / "
                                  f"{res['bytes'] // 1048576} MB）")
                    except Exception as e:
                        print(f"[warn] 视频打包失败 -> {e}")
                        traceback.print_exc(file=lw)
            lw.flush()

    task.log(f"[结束] 状态={task.status} 用时={time.time()-task.started:.0f}s")
    task.finished = time.time()


# ---------------------------------------------------------------- 环境检测

def _win_reg_version():
    try:
        import winreg
    except ImportError:
        return None, None
    paths = [
        (winreg.HKEY_CURRENT_USER, r"Software\Google\Chrome\BLBeacon"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Google\Chrome\BLBeacon"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Google\Update\Clients\{8A69D345-D564-463c-AFF1-A69D9E530F96}"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\WOW6432Node\Google\Update\Clients\{8A69D345-D564-463c-AFF1-A69D9E530F96}"),
        (winreg.HKEY_CURRENT_USER,
         r"SOFTWARE\Google\Update\Clients\{8A69D345-D564-463c-AFF1-A69D9E530F96}"),
    ]
    for root, sub in paths:
        try:
            k = winreg.OpenKey(root, sub)
            for name in ("version", "pv"):
                try:
                    v, _ = winreg.QueryValueEx(k, name)
                    if v and re.match(r"^\d+(\.\d+){2,3}$", str(v)):
                        winreg.CloseKey(k)
                        return str(v), f"注册表 {sub.split(chr(92))[0]}"
                except OSError:
                    continue
            winreg.CloseKey(k)
        except OSError:
            continue
    return None, None


def _scan_chrome_exe():
    """扫描常见安装路径，从目录名/文件版本取版本号"""
    cands = []
    env = os.environ
    bases = [env.get("ProgramFiles"), env.get("ProgramFiles(x86)"),
             env.get("LOCALAPPDATA"), env.get("ProgramW6432"),
             r"C:\Program Files", r"C:\Program Files (x86)",
             str(Path.home() / "AppData" / "Local")]
    for base in bases:
        if not base:
            continue
        cands += [
            Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(base) / "Google" / "Chrome Beta" / "Application" / "chrome.exe",
            Path(base) / "Google" / "Chrome Dev" / "Application" / "chrome.exe",
        ]
    for exe in cands:
        if exe.exists():
            # 同目录下形如 131.0.6778.86 的版本子目录
            vers = [p.name for p in exe.parent.iterdir()
                    if p.is_dir() and re.match(r"^\d+(\.\d+){2,3}$", p.name)]
            ver = sorted(vers, key=lambda s: [int(x) for x in s.split(".")])[-1] if vers else None
            if not ver:
                ver = _pe_version(exe)
            return str(exe), ver
    return None, None


def _pe_version(exe: Path):
    """PowerShell 读文件版本（兜底）"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Item '{exe}').VersionInfo.ProductVersion"],
            capture_output=True, text=True, timeout=15)
        v = (out.stdout or "").strip()
        if re.match(r"^\d+(\.\d+){2,3}$", v):
            return v
    except Exception:
        pass
    return None


def detect_chrome():
    ver, src = _win_reg_version()
    path = None
    if not ver:
        path, ver = _scan_chrome_exe()
        src = "安装目录扫描" if ver else None
    if ver and not path:
        p, _ = _scan_chrome_exe()
        path = str(p) if p else None
    return {"version": ver, "path": path, "source": src,
            "major": int(ver.split(".")[0]) if ver else None}


def playwright_browsers():
    """检查 Playwright 自带的 chromium 是否已安装"""
    base = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH",
                               Path.home() / "AppData" / "Local" / "ms-playwright"))
    try:
        dirs = [p.name for p in base.iterdir()
                if p.is_dir() and p.name.startswith("chromium")]
    except Exception:
        dirs = []
    return {"root": str(base), "installed": dirs, "ok": bool(dirs)}


# ---------------------------------------------------------------- 驱动下载

CFT_API = "https://googlechromelabs.github.io/chrome-for-testing/known-good-versions-with-downloads.json"
NPM_MIRROR = "https://registry.npmmirror.com/-/binary/chrome-for-testing/"
# Playwright 内核的国内镜像（目录结构同官方 builds/chromium/<rev>/）
PW_MIRROR = "https://cdn.npmmirror.com/binaries/playwright"


def driver_links(version: str):
    """返回该 Chrome 版本可用的 chromedriver 下载候选"""
    out = []
    major = int(version.split(".")[0]) if version else None

    # 1) Chrome for Testing（Chrome >= 115）
    if major and major >= 115:
        try:
            r = requests.get(CFT_API, timeout=12)
            data = r.json()
            hit = None
            for v in reversed(data.get("versions", [])):
                if v.get("version", "").startswith(f"{version.split('.')[0]}."):
                    if v["version"] == version:
                        hit = v
                        break
                    if hit is None:
                        hit = v  # 同 major 的最新一个
            if hit:
                dl = hit.get("downloads", {}).get("chromedriver", [])
                for item in dl:
                    if item.get("platform") in ("win64", "win32"):
                        out.append({
                            "name": f"Chrome for Testing · chromedriver {hit['version']} · {item['platform']}",
                            "url": item["url"], "tag": "官方精确匹配", "recommend": True})
        except Exception as e:
            out.append({"name": "官方接口查询失败（可能网络不通）", "url": "", "tag": f"{e}"})

    # 2) npmmirror 国内镜像
    if major:
        out.append({
            "name": f"npmmirror 国内镜像 · chromedriver {major}.x 目录",
            "url": f"https://registry.npmmirror.com/-/binary/chromedriver/",
            "tag": "国内加速", "recommend": major >= 115 and not any(x.get("recommend") for x in out)})

    # 3) 老版本
    if major and major < 115:
        try:
            r = requests.get(
                f"https://chromedriver.storage.googleapis.com/LATEST_RELEASE_{major}", timeout=8)
            v = (r.text or "").strip()
            if v:
                out.append({"name": f"旧版仓库 · chromedriver {v} (win32)",
                            "url": f"https://chromedriver.storage.googleapis.com/{v}/chromedriver_win32.zip",
                            "tag": "官方", "recommend": True})
        except Exception:
            pass

    # 4) 官方下载页
    out.append({"name": "Chrome 官方驱动下载页（含最新版）",
                "url": "https://developer.chrome.google.cn/docs/chromedriver/downloads",
                "tag": "官方入口"})
    out.append({"name": "Chrome for Testing 总下载页",
                "url": "https://googlechromelabs.github.io/chrome-for-testing/",
                "tag": "官方入口"})
    return out


# ---------------------------------------------------------------- API

def _count_product_assets(out_root: Path) -> tuple:
    """数一下产出目录里已落的商品主图 / 商品视频文件数"""
    ni = nv = 0
    try:
        if not out_root.is_dir():
            return 0, 0
        for sd in out_root.iterdir():
            if not sd.is_dir():
                continue
            for name, key in (("images", "i"), ("video", "v")):
                sub = sd / name
                if sub.is_dir():
                    n = sum(1 for f in sub.iterdir() if f.is_file())
                    if key == "i":
                        ni += n
                    else:
                        nv += n
    except Exception:
        pass
    return ni, nv


class RunRequest(BaseModel):
    text: str
    domain: str = "ae"
    want: str = "all"                # all / product / aplus
    both: bool = True
    forceMobile: bool = False
    aplusMode: str = "auto"          # auto / standard / premium
    downloadImages: bool = False
    includeBrandStory: bool = False
    screenshot: bool = False
    hires: int = 0
    delay: float = 6
    retry: int = 2
    headed: bool = False
    proxy: str = ""
    userDataDir: str = ""
    persist: bool = True
    buildCombined: bool = True        # 抓完生成合集 HTML
    packageImages: bool = True        # 抓完打包 A+ 图片
    workers: int = 0                  # 并行路数；0 = 用预热池的规模
    downloadProductImages: bool = False   # 下载商品主图到 <SKU>/images/
    downloadVideos: bool = False          # 下载商品视频
    videoQuality: int = 1080              # 视频首选清晰度
    mergeVideos: bool = False             # True=多个视频合成单个 mp4；False=按原样分开
    packageProductImages: bool = False    # 打包 product_images.zip
    packageProductVideos: bool = False    # 打包 product_videos.zip
    stallTimeout: int = 300               # 秒：连续多久没有任何 SKU 完成就判定卡死（0=关闭）


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/api/env")
def api_env():
    ch = detect_chrome()
    pw = playwright_browsers()
    ch["drivers"] = driver_links(ch["version"]) if ch["version"] else []
    ff = {"ok": False, "path": "", "version": ""}
    if vdl is not None:
        fp = vdl.ffmpeg_path()
        if fp:
            ff["ok"] = True
            ff["path"] = fp
            try:
                rc, out = vdl._run([fp, "-version"])
                ff["version"] = (out.splitlines() or [""])[0][:60] if rc == 0 else ""
            except Exception:
                pass
    return {"chrome": ch, "playwright": pw, "ffmpeg": ff,
            "python": sys.version.split()[0],
            "version": V.__version__,
            "app": V.APP_NAME,
            "frozen": UPD.is_frozen(),
            "has_state": STATE_FILE.exists(),
            "outdir": str(WEB_OUT)}


# ---------------------------------------------------------------- 版本与更新

def _watch_and_exit():
    """自替换脚本已接管 —— 等它准备好就退出主进程"""
    for _ in range(600):
        if UPDATER.should_exit():
            time.sleep(1.8)
            os._exit(0)
        time.sleep(0.5)


@app.get("/api/version")
def api_version():
    return {"version": V.__version__, "app": V.APP_NAME, "repo": V.GITHUB_REPO,
            "frozen": UPD.is_frozen(), "has_token": UPDATER.has_token(),
            "releases_page": V.RELEASES_PAGE}


@app.get("/api/update/check")
def api_update_check(force: int = 0):
    return UPDATER.check(force=bool(force))


@app.post("/api/update/download")
def api_update_download(req: dict = Body(default={})):
    req = req or {}
    url, name = req.get("url") or "", req.get("name") or V.ASSET_NAME
    asset_id = req.get("asset_id")
    if not url:
        info = UPDATER.check()
        url = info.get("download_url") or ""
        asset_id = info.get("download_asset_id")
        exe = next((a for a in (info.get("assets") or []) if a.get("is_exe")), None)
        if exe:
            name = exe.get("name") or name
            asset_id = asset_id or exe.get("id")
    if not url:
        raise HTTPException(400, "这个版本没有可下载的 exe")
    if not UPDATER.start_download(url, name, asset_id):
        raise HTTPException(409, "已有下载任务在进行中")
    if UPD.is_frozen():
        threading.Thread(target=_watch_and_exit, daemon=True).start()
    return {"ok": True, "name": name}


@app.get("/api/update/status")
def api_update_status():
    return UPDATER.status()


@app.get("/api/driver/link")
def api_driver_link(version: str = ""):
    ch = detect_chrome()
    v = version or ch.get("version") or ""
    return {"version": v, "links": driver_links(v)}


def playwright_cli_cmd(*args):
    """Playwright CLI 调用命令（源码模式走 python -m，exe 模式走内置 node）"""
    if UPD.is_frozen():
        try:
            import playwright as _pw
            drv = Path(_pw.__file__).resolve().parent / "driver"
            node = drv / ("node.exe" if os.name == "nt" else "node")
            cli = drv / "package" / "cli.js"
            if node.exists() and cli.exists():
                return [str(node), str(cli), *args]
        except Exception:
            pass
    return [sys.executable, "-m", "playwright", *args]


def _start_playwright_install() -> str:
    """启动内核安装任务，返回 task_id（供环境面板与一键修复共用）"""
    tid = f"env-{int(time.time())}"
    t = Task(tid, [], "", {})
    t.status = "running"
    with TASKS_LOCK:
        TASKS[tid] = t

    def _work():
        lw = LogWriter(t)
        try:
            bp = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "(默认用户目录)"
            t.log(f"内核安装目录：{bp}")
            t.log("[提示] 下载过程中若出现 DeprecationWarning 一类提示，是 node "
                  "运行时的版本提醒，可以忽略，不影响安装结果")

            def run(cmd, extra_env=None, tag=""):
                e = dict(os.environ)
                if extra_env:
                    e.update(extra_env)
                t.log(f"$ {' '.join(cmd)}" + (f"   {tag}" if tag else ""))
                bad = 0
                pr = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True,
                                      encoding="utf-8", errors="replace",
                                      cwd=str(HERE), env=e)
                for line in pr.stdout:
                    s = line.rstrip()
                    t.log(s)
                    if re.search(r"Failed to download|ECONNRESET|ETIMEDOUT|"
                                 r"EAI_AGAIN|getaddrinfo|socket hang up|"
                                 r"timed out", s, re.I):
                        bad += 1
                pr.wait()
                t.log(f"[exit] {pr.returncode}")
                return pr.returncode, bad

            cmd = playwright_cli_cmd("install", "chromium")
            rc_all, bad = run(cmd)
            # 官方源在国内经常连不上（CDN 超时），自动换国内镜像再来一次
            if (rc_all != 0 or bad) and not playwright_browsers().get("ok"):
                t.log("[重试] 官方源不可用，改用国内镜像 …")
                rc_all, bad = run(cmd, {"PLAYWRIGHT_DOWNLOAD_HOST": PW_MIRROR},
                                  tag="国内镜像")
            if sys.platform.startswith("linux"):
                rc_all, _ = run(playwright_cli_cmd("install-deps"))
            # 退出码不够说明问题，直接按目录核对，给一句明确结论
            info = playwright_browsers()
            if info.get("ok"):
                t.log(f"[ok] 内核已就绪：{', '.join(info['installed'])}（{info['root']}）")
            else:
                t.log(f"[错误] 安装结束但没找到 chromium，目录：{info.get('root')}"
                      + ("" if rc_all == 0 else f"，退出码 {rc_all}"))
                t.log("       请检查网络/代理后点「一键修复」重试；公司网络可先关掉代理再装")
            # 装完把新的内核路径同步给池子（下次预热会重新探测）
            try:
                import playwright
                t.log(f"内核目录已刷新：{playwright.__file__}")
            except Exception:
                pass
        except Exception as e:
            t.log(f"[错误] {e}")
        finally:
            lw.flush()
            t.status = "done"
            t.finished = time.time()
            t.log("[结束]")

    threading.Thread(target=_work, daemon=True).start()
    return tid


@app.post("/api/env/install-playwright")
def api_install_playwright():
    """一键安装 Playwright 自带的 chromium"""
    return {"task_id": _start_playwright_install()}


@app.post("/api/env/install-ffmpeg")
def api_install_ffmpeg():
    """一键安装 ffmpeg（商品视频转 mp4 需要）—— 优先 winget，失败则提示手动装"""
    tid = f"env-{int(time.time())}"
    t = Task(tid, [], "", {})
    t.status = "running"
    with TASKS_LOCK:
        TASKS[tid] = t

    def _work():
        lw = LogWriter(t)
        try:
            if vdl is None:
                t.log("[错误] 视频模块不可用")
                return
            if vdl.has_ffmpeg():
                t.log(f"[跳过] 已检测到 ffmpeg：{vdl.ffmpeg_path()}")
                return
            wg = shutil.which("winget")
            if not wg:
                t.log("[错误] 没有找到 winget，请手动安装 ffmpeg 后重试")
                t.log("       下载：https://www.gyan.dev/ffmpeg/builds/  解压后把 bin 加入 PATH")
                return
            cmd = [wg, "install", "--id", "Gyan.FFmpeg.Essentials", "-e",
                   "--accept-source-agreements", "--accept-package-agreements",
                   "--disable-interactivity"]
            t.log(f"$ {' '.join(cmd)}")
            pr = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True,
                                  encoding="utf-8", errors="replace", cwd=str(HERE))
            for line in pr.stdout:
                t.log(line.rstrip())
            pr.wait()
            t.log(f"[exit] {pr.returncode}")
            vdl._FFMPEG_CACHE.update(path=None, probed=False)
            if vdl.has_ffmpeg():
                t.log(f"[完成] ffmpeg 就绪：{vdl.ffmpeg_path()}")
            else:
                t.log("[提示] 装完请重启本程序，让新的 PATH 生效")
        except Exception as e:
            t.log(f"[错误] {e}")
        finally:
            lw.flush()
            t.status = "done"
            t.finished = time.time()
            t.log("[结束]")

    threading.Thread(target=_work, daemon=True).start()
    return {"task_id": tid}


@app.post("/api/run")
def api_run(req: RunRequest):
    items, bad = parse_inputs(req.text)
    if not items:
        raise HTTPException(400, "没有识别到有效的 ASIN 或链接")
    tid = time.strftime("%Y%m%d-%H%M%S")
    t = Task(tid, items, req.domain, req.dict())
    with TASKS_LOCK:
        TASKS[tid] = t
    threading.Thread(target=run_task, args=(t,), daemon=True).start()
    return {"task_id": tid, "count": len(items), "bad": bad,
            "asins": [{"sku": s, "asin": a, "domain": d or req.domain}
                      for s, a, d in items]}


@app.get("/api/task/{tid}")
def api_task(tid: str, since: int = 0):
    t = TASKS.get(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    d = t.since(since)
    ni, nv = _count_product_assets(t.outdir)
    d.update({"id": t.id, "status": t.status, "progress": t.progress,
              "results": t.results, "combined": t.combined, "workers": t.workers,
              "zipfile": t.zipfile, "images_zip": t.images_zip,
              "videos_zip": t.videos_zip, "prod_images": ni, "prod_videos": nv,
              "started": t.started, "finished": t.finished,
              "outdir": str(t.outdir)})
    return d


@app.post("/api/task/{tid}/stop")
def api_stop(tid: str):
    t = TASKS.get(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    t.stop_flag = True
    t.log("[停止] 收到停止请求，当前步骤完成后退出")
    return {"ok": True}


@app.get("/api/tasks")
def api_tasks():
    return [{"id": t.id, "status": t.status, "progress": t.progress,
             "combined": t.combined, "started": t.started}
            for t in sorted(TASKS.values(), key=lambda x: -x.started)]


# ---------------------------------------------------------------- 浏览器预热池

class PreheatRequest(BaseModel):
    size: int = POOL_SIZE
    site: str = "ae"
    mobileSize: int | None = None      # 移动端常驻会话数，默认 3；0 = 不预热


@app.post("/api/pool/preheat")
def api_pool_preheat(req: PreheatRequest):
    size = max(1, min(int(req.size or POOL_SIZE), 12))
    mob = None
    if req.mobileSize is not None:
        mob = max(0, min(int(req.mobileSize), 6))
    if not POOL.preheat_async(size, req.site, mob):
        raise HTTPException(409, "正在预热中，请稍候")
    return {"ok": True, "size": size,
            "mobileSize": POOL.status().get("mobile_size")}


@app.get("/api/pool/status")
def api_pool_status():
    st = POOL.status()
    st["default_size"] = POOL_SIZE
    return st


@app.post("/api/pool/close")
def api_pool_close():
    POOL.close()
    return {"ok": True}


@app.post("/api/pool/repair")
def api_pool_repair():
    """一键修复：清残留进程 / 清锁 / 体检配置目录与内核；缺内核时自动下载"""
    rep = POOL.repair()
    if rep.get("need_install"):
        rep["task_id"] = _start_playwright_install()
    return rep


@app.get("/api/pool/diagnose")
def api_pool_diagnose():
    """预热失败时给用户「一键复制诊断」用"""
    d = POOL.diagnose()
    try:
        d["chrome"] = detect_chrome()
    except Exception as e:
        d["chrome"] = {"error": str(e)}
    try:
        d["playwright"] = playwright_browsers()
    except Exception as e:
        d["playwright"] = {"error": str(e)}
    d["version"] = V.__version__
    d["app_dir"] = str(BASE)
    return d


# ---------------------------------------------------------------- 已有产物的再加工
#   抓取时没勾「下载图片」/ 抓完才想起要合集 —— 这里让已有目录随时能补


def scan_history():
    """扫描 web_out/* 目录，把已完成的产物还原成可操作条目"""
    out = []
    try:
        dirs = [d for d in WEB_OUT.iterdir() if d.is_dir() and not d.name.startswith("_")]
    except Exception:
        return out
    for d in sorted(dirs, key=lambda p: -p.stat().st_mtime):
        skus = []
        for sub in sorted(d.iterdir()):
            if not sub.is_dir():
                continue
            vps = {}
            for vp in ("desktop", "mobile"):
                cj = sub / vp / "content.json"
                if not cj.exists():
                    continue
                try:
                    meta = json.loads(cj.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
                vps[vp] = {
                    "has": meta.get("has_aplus"),
                    "modules": meta.get("module_count"),
                    "images": meta.get("image_count"),
                    "maxw": meta.get("max_image_width"),
                    "kind": meta.get("aplus_kind") or
                            ("premium" if meta.get("is_premium_candidate") else "standard"),
                    "skipped": bool(meta.get("mobile_skipped")),
                    "evidence": meta.get("premium_evidence") or [],
                }

            # 商品链接信息
            product = None
            pdata = {}
            pj = sub / "product.json"
            if pj.exists():
                try:
                    pdata = json.loads(pj.read_text(encoding="utf-8"))
                except Exception:
                    pdata = {}
                if pdata:
                    vids = pdata.get("videos") or []
                    idir = sub / "images"
                    vdir = sub / "video"
                    product = {
                        "title": (pdata.get("title") or "")[:80],
                        "bullets": len(pdata.get("bullets") or []),
                        "images": len(pdata.get("images") or []),
                        "videos": len(vids),
                        "highlights": bool(pdata.get("highlights")),
                        "brand": pdata.get("brand") or "",
                        "price": pdata.get("price") or "",
                        "localImages": len([f for f in idir.iterdir() if f.is_file()])
                                       if idir.is_dir() else 0,
                        "localVideos": len([f for f in vdir.iterdir() if f.is_file()])
                                       if vdir.is_dir() else 0,
                    }
            if not vps and not product:
                continue

            dm = {}
            for vp in ("desktop", "mobile"):
                cj = sub / vp / "content.json"
                if cj.exists():
                    try:
                        dm = json.loads(cj.read_text(encoding="utf-8"))
                    except Exception:
                        dm = {}
                    if dm:
                        break
            skus.append({
                "sku": sub.name,
                "asin": dm.get("asin") or pdata.get("asin") or "",
                "viewports": vps,
                "product": product,
                "kind": dm.get("aplus_kind") or
                        ("premium" if dm.get("is_premium_candidate") else ("standard" if dm else "")),
                "evidence": dm.get("premium_evidence") or [],
            })

        zp = d / "aplus_images.zip"
        cp = d / "combined.html"
        pz = d / "product_images.zip"
        vz = d / "product_videos.zip"
        has_product = any(s.get("product") for s in skus)
        out.append({
            "id": d.name,
            "dir": d.relative_to(WEB_OUT).as_posix(),
            "skus": skus,
            "sku_count": len(skus),
            "has_product": has_product,
            "product_count": sum(1 for s in skus if s.get("product")),
            "has_zip": zp.exists(),
            "zip_bytes": zp.stat().st_size if zp.exists() else 0,
            "has_combined": cp.exists(),
            "combined_bytes": cp.stat().st_size if cp.exists() else 0,
            "has_product_zip": pz.exists(),
            "product_zip_bytes": pz.stat().st_size if pz.exists() else 0,
            "has_video_zip": vz.exists(),
            "video_zip_bytes": vz.stat().st_size if vz.exists() else 0,
            "video_count": sum(s.get("product", {}).get("localVideos", 0)
                               for s in skus if s.get("product")),
            "image_count": sum(s.get("product", {}).get("localImages", 0)
                               for s in skus if s.get("product")),
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(d.stat().st_mtime)),
        })
    return out


@app.get("/api/history")
def api_history():
    return {"items": scan_history()}


@app.get("/api/history/{tid}/download/zip")
def api_history_zip(tid: str):
    p = WEB_OUT / tid / "aplus_images.zip"
    if not p.exists():
        raise HTTPException(404, "还没有图片压缩包，请先点「重新打包」")
    return FileResponse(str(p), media_type="application/zip",
                        filename=f"Aplus_images_{tid}.zip")


@app.get("/api/history/{tid}/download/combined")
def api_history_combined(tid: str):
    p = WEB_OUT / tid / "combined.html"
    if not p.exists():
        raise HTTPException(404, "还没有合集 HTML，请先点「重建合集」")
    return FileResponse(str(p), media_type="text/html",
                        filename=f"Aplus_combined_{tid}.html")


# ------------------------------------------------ 商品主图 / 商品视频（按需打包）

def _build_product_zip(kind: str, d: Path) -> Path:
    """按需打包：zip 不存在就现打一份。kind = images | videos"""
    if vdl is None:
        raise HTTPException(500, "打包模块不可用")
    zname = "product_images.zip" if kind == "images" else "product_videos.zip"
    zpath = d / zname
    # 有历史 zip 且不旧于任何图片/视频文件 -> 直接用
    if zpath.exists():
        newest = 0.0
        for sd in d.iterdir():
            if not sd.is_dir():
                continue
            sub = sd / ("images" if kind == "images" else "video")
            if sub.is_dir():
                for f in sub.iterdir():
                    if f.is_file():
                        newest = max(newest, f.stat().st_mtime)
        if newest <= zpath.stat().st_mtime:
            return zpath
    if kind == "images":
        res = vdl.package_product_images(d, None, zpath)
    else:
        res = vdl.package_videos(d, None, zpath)
    if res.get("empty"):
        try:
            zpath.unlink()
        except Exception:
            pass
        what = "商品主图" if kind == "images" else "商品视频"
        raise HTTPException(404, f"没有可打包的{what}（未勾选下载，或该批商品没有）")
    return zpath


@app.get("/api/download/product-images.zip")
def api_download_product_images(dir: str = ""):
    d = _resolve_dir(dir)
    p = _build_product_zip("images", d)
    return FileResponse(str(p), media_type="application/zip",
                        filename=f"商品主图_{d.name}.zip")


@app.get("/api/download/product-videos.zip")
def api_download_product_videos(dir: str = ""):
    d = _resolve_dir(dir)
    p = _build_product_zip("videos", d)
    return FileResponse(str(p), media_type="application/zip",
                        filename=f"商品视频_{d.name}.zip")


@app.get("/api/output/file")
def api_output_file(dir: str = "", rel: str = ""):
    """下载产出目录里的单个文件（如某个 SKU 的 mp4 / 主图）"""
    d = _resolve_dir(dir).resolve()
    p = (d / rel).resolve()
    if not str(p).startswith(str(d)) or not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(str(p), filename=p.name)


# ---------------------------------------------------------------- 商品信息导出

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _cd(filename: str) -> str:
    """HTTP 头只能带 latin-1，中文文件名走 RFC 5987"""
    from urllib.parse import quote
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def _resolve_dir(tid: str) -> Path:
    """tid 为空时取最近一次产出"""
    if tid:
        d = WEB_OUT / tid
        if not d.is_dir():
            raise HTTPException(404, "输出目录不存在")
        return d
    dirs = sorted((p for p in WEB_OUT.iterdir()
                   if p.is_dir() and not p.name.startswith("_")),
                  key=lambda p: -p.stat().st_mtime)
    if not dirs:
        raise HTTPException(404, "还没有任何产出")
    return dirs[0]


@app.get("/api/export/product.xlsx")
def api_export_product_xlsx(dir: str = ""):
    d = _resolve_dir(dir)
    rows = exp.collect(d)
    if not rows:
        raise HTTPException(404, "该次任务里没有商品信息（未勾选「商品信息」或全部失败）")
    name = f"商品信息_{d.name}.xlsx"
    return Response(content=exp.build_xlsx(rows), media_type=XLSX_MIME,
                    headers={"Content-Disposition": _cd(name)})


@app.get("/api/export/tool.xlsx")
def api_export_tool_xlsx(dir: str = ""):
    """可直接上传到「批量文案重构」的导入表（前 8 列严格对齐其导入要求）"""
    d = _resolve_dir(dir)
    rows = exp.collect(d)
    if not rows:
        raise HTTPException(404, "该次任务里没有商品信息，无法生成改写导入表")
    name = f"批量改写导入_{d.name}.xlsx"
    return Response(content=exp.build_tool_xlsx(rows), media_type=XLSX_MIME,
                    headers={"Content-Disposition": _cd(name)})


@app.get("/api/history/{tid}/export/product.xlsx")
def api_history_product_xlsx(tid: str):
    return api_export_product_xlsx(tid)


@app.get("/api/history/{tid}/export/tool.xlsx")
def api_history_tool_xlsx(tid: str):
    return api_export_tool_xlsx(tid)


@app.get("/api/open")
def api_open(path: str = ""):
    """在资源管理器 / 浏览器中打开目录或文件"""
    try:
        target = (BASE / path) if path else WEB_OUT
        target = target.resolve()
        os.startfile(str(target))  # noqa: S606
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))


app.mount("/out", StaticFiles(directory=str(WEB_OUT)), name="out")

if __name__ == "__main__":
    import uvicorn
    # 无控制台环境（pythonw / 打包）下 sys.stdout / sys.stderr 为 None，
    # uvicorn 的彩色格式化器会调 isatty() 崩掉，先补兜底流
    if sys.stdout is None or sys.stderr is None:
        _sink = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _sink
        if sys.stderr is None:
            sys.stderr = _sink
    url = f"http://127.0.0.1:{PORT}"
    print(f"\n  {V.APP_NAME} 已启动 -> {url}\n")
    threading.Timer(1.2, lambda: (os.startfile(url) if sys.platform == "win32" else None)).start()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
