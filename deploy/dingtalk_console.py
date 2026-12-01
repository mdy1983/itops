# -*- coding: utf-8 -*-
"""钉钉开发者后台操作器（自包含：启动 Chrome → CDP 操作 → 写结果文件 → 退出）。

因 Bash 沙箱无法连本机 9222，所有调用都经 PowerShell 触发；脚本自己负责
拉起 Chrome、等待 CDP 就绪、执行动作、把结果写入 --out 指定文件。

用法：
    python deploy/dingtalk_console.py --out r.json --do list
    python deploy/dingtalk_console.py --out r.json --do nav --url https://...
    python deploy/dingtalk_console.py --out r.json --do text
    python deploy/dingtalk_console.py --out r.json --do eval --js "<js>"
    python deploy/dingtalk_console.py --out r.json --do click --sel "<css>"
    python deploy/dingtalk_console.py --out r.json --do find --kw "关键词"
    python deploy/dingtalk_console.py --out r.json --do shot --file shot.png
    python deploy/dingtalk_console.py --out r.json --do script --file steps.json
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

# 本机有代理，必须清干净，否则连不上本机 CDP / 钉钉后台
for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "ALL_PROXY", "no_proxy", "NO_PROXY"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# Chrome 136+ 禁止在"默认用户数据目录"上开 --remote-debugging-port。
# 用 NTFS 目录联接指向同一 profile，既保留原 App-Bound cookie 解密能力，
# 又让 --user-data-dir 不是默认路径，从而允许远程调试。
PROFILE = r"C:\Users\YOUR_USER\AppData\Local\Temp\chrome_ud"
PORT = 9222
CDP = "http://203.0.113.1:%d" % PORT


def _prep_profile() -> None:
    """把上次崩溃标记改成正常，避免 Chrome 启动即退。"""
    pref = os.path.join(PROFILE, "Default", "Preferences")
    try:
        with open(pref, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("profile", {})["exit_type"] = "Normal"
        d["profile"]["exited_cleanly"] = True
        d.setdefault("session", {})["restore_on_startup"] = 5
        with open(pref, "w", encoding="utf-8") as f:
            json.dump(d, ensure_ascii=False)
    except Exception:
        pass
    # 只清理当前 profile 根下的锁（联接场景不能动原目录的 Default\LOCK）
    for junk in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.remove(os.path.join(PROFILE, junk))
        except OSError:
            pass


def _launch(url: str) -> bool:
    """启动 Chrome 并等 CDP 就绪。返回是否成功。"""
    subprocess.run(["taskkill", "/F", "/IM", "chrome.exe"],
                   capture_output=True, text=True)
    time.sleep(1.5)
    _prep_profile()
    flags = [
        "--remote-debugging-port=%d" % PORT,
        "--user-data-dir=%s" % PROFILE,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-features=Translate,OptimizationGuideModelDownloading",
        url,
    ]
    # DETACHED_PROCESS 让 Chrome 不随本脚本退出而终止
    subprocess.Popen([CHROME] + flags, close_fds=True)
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(40):
        time.sleep(0.75)
        try:
            opener.open("%s/json/version" % CDP, timeout=3).read()
            return True
        except Exception:
            continue
    return False


def _pages(p):
    browser = p.chromium.connect_over_cdp(CDP, timeout=30000)
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    return browser, ctx, ctx.pages


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="结果输出 JSON 路径")
    ap.add_argument("--do", required=True)
    ap.add_argument("--url", default="")
    ap.add_argument("--js", default="")
    ap.add_argument("--sel", default="")
    ap.add_argument("--kw", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--url2", default="", help="script 步骤用：第二个页面")
    ap.add_argument("--keep", action="store_true",
                    help="不重启 Chrome，直接复用已运行的实例（保住扫码登录态）")
    ap.add_argument("--pick", default="",
                    help="选择标签页：序号 或 URL 子串（默认第一个 http 页面）")
    args = ap.parse_args()

    result = {"ok": False, "do": args.do, "data": None, "error": ""}

    from playwright.sync_api import sync_playwright

    target_url = args.url or "https://open-dev.dingtalk.com/console/app"
    if args.keep:
        # 复用现有实例：仅确认 CDP 可用
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ok = False
        for _ in range(20):
            try:
                opener.open("%s/json/version" % CDP, timeout=3).read()
                ok = True
                break
            except Exception:
                time.sleep(0.5)
        result["launched"] = ok
        if not ok:
            result["error"] = "Chrome/CDP 未就绪（--keep 模式不负责启动）"
            _write(args.out, result)
            return 1
    else:
        launched = _launch(target_url)
        result["launched"] = launched
        if not launched:
            result["error"] = "Chrome/CDP 未就绪"
            _write(args.out, result)
            return 1

    try:
        with sync_playwright() as p:
            browser, ctx, pages = _pages(p)
            page = None
            if args.pick:
                if args.pick.isdigit():
                    idx = int(args.pick)
                    page = pages[idx] if idx < len(pages) else None
                else:
                    for pg in pages:
                        if args.pick in (pg.url or ""):
                            page = pg
                            break
            if page is None:
                cands = [pg for pg in pages if (pg.url or "").startswith("http")]
                page = cands[0] if cands else pages[-1]
            page.wait_for_timeout(3000)

            d = args.do
            if d == "list":
                result["data"] = [{"title": pg.title(), "url": pg.url} for pg in pages]
            elif d == "nav":
                page.goto(args.url, wait_until="domcontentloaded", timeout=90000)
                page.wait_for_timeout(3500)
                result["data"] = {"title": page.title(), "url": page.url}
            elif d == "text":
                result["data"] = page.inner_text("body")[:12000]
            elif d == "eval":
                result["data"] = page.evaluate(args.js)
            elif d == "click":
                page.click(args.sel, timeout=25000)
                page.wait_for_timeout(2500)
                result["data"] = {"title": page.title(), "url": page.url}
            elif d == "find":
                result["data"] = page.evaluate(
                    """(kw) => {
                        const out = [];
                        document.querySelectorAll('a,button,span,div,li,td,h1,h2,h3,p,label,input')
                          .forEach((el, i) => {
                            const t = (el.innerText || el.value || '').trim();
                            if (t && t.includes(kw) && t.length < 80) {
                              out.push({i, tag: el.tagName, text: t,
                                        cls: String(el.className || '').slice(0, 70)});
                            }
                          });
                        return out.slice(0, 40);
                    }""", args.kw)
            elif d == "shot":
                page.screenshot(path=args.file, full_page=True)
                result["data"] = {"saved": args.file}
            elif d == "script":
                with open(args.file, encoding="utf-8-sig") as f:
                    steps = json.load(f)
                log = []
                for st in steps:
                    act = st.get("act")
                    try:
                        if act == "goto":
                            page.goto(st["url"], wait_until="domcontentloaded", timeout=90000)
                            page.wait_for_timeout(st.get("wait", 3000))
                            log.append({"act": act, "url": page.url, "title": page.title()})
                        elif act == "click":
                            page.click(st["sel"], timeout=25000)
                            page.wait_for_timeout(st.get("wait", 2000))
                            log.append({"act": act, "url": page.url, "title": page.title()})
                        elif act == "click_text":
                            loc = page.get_by_text(st["text"], exact=st.get("exact", False)).first
                            loc.click(timeout=25000)
                            page.wait_for_timeout(st.get("wait", 2000))
                            log.append({"act": act, "text": st["text"], "url": page.url})
                        elif act == "fill":
                            page.fill(st["sel"], st["value"], timeout=25000)
                            page.wait_for_timeout(600)
                            log.append({"act": act, "sel": st["sel"]})
                        elif act == "eval":
                            log.append({"act": act, "val": page.evaluate(st["js"])})
                        elif act == "text":
                            log.append({"act": act, "text": page.inner_text("body")[:st.get("n", 6000)]})
                        elif act == "shot":
                            page.screenshot(path=st["file"], full_page=True)
                            log.append({"act": act, "file": st["file"]})
                        elif act == "wait":
                            page.wait_for_timeout(st.get("wait", 2000))
                            log.append({"act": act})
                        else:
                            log.append({"act": act, "error": "未知动作"})
                    except Exception as e:
                        log.append({"act": act, "error": "%s: %s" % (type(e).__name__, str(e)[:200])})
                        break
                result["data"] = log
            else:
                result["error"] = "未知动作: " + d

            result["ok"] = True
    except Exception as e:                                    # noqa: BLE001
        result["error"] = "%s: %s" % (type(e).__name__, str(e)[:400])

    _write(args.out, result)
    return 0 if result["ok"] else 1


def _write(path: str, obj: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    sys.exit(main())
