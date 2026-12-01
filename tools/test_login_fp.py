# -*- coding: utf-8 -*-
"""
test_login_fp.py — 登录页「误报收紧」回归测试

背景：历史累计 139 条 login 告警全是误报，命中词来自页面自带的
  · 已登录用户菜单：「修改密码」「退出登录」「个人信息」
  · 腾讯云控制台提示条：「切换登录方式」「子用户登录」「登录方式全新升级」
本次收紧（monitor_detect.login_verdict）：
  ① 「请输入密码/用户名…」表单强提示 -> 仍判登录（最高优先级）
  ② 命中反向特征（退出登录 / 修改密码 / 切换登录方式 …）-> 不判登录
  ③ 弱判据（单独的"密码+登录"、"登录+验证码/扫码"）额外要求画面稀疏
     （真登录页是少内容的大表单；业务仪表盘 edge_density 明显更高）

测试内容：
  1. 历史真实误报样本回放（用记录里存的 OCR + 指标）-> 不再判登录
  2. 各类真登录页 -> 仍判登录（不被误伤）
  3. 反向特征与表单强提示的优先级
  4. 三个配置开关的开关效果
  5. analyze_screen 集成：不因新增指标字段报错
"""
import json
import sys
from pathlib import Path

from PIL import Image

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_detect as detect

PASS, FAIL = 0, 0


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


CFG = {"login_negative_check": True, "login_weak_need_sparse": True, "login_weak_edge_max": 0.03}


def verdict(ocr: str, edge: float = 0.06, colors: int = 1500, cfg=None):
    return detect.login_verdict(ocr, {"edge_density": edge, "unique_colors": colors},
                                cfg if cfg is not None else CFG)


# 历史真实误报样本（OCR 取自 shots/*/record.json 里 status=login 的记录，指标取当时截图）
REAL_FP = [
    ("示例平台-用户菜单(87 条那类)",
     "运营管理 | 能原管理 | 示例集团 | 首页概览 | 个人信息 | 个人二维码 | 修改密码 | 数据平台概览 | 退出登录 | 数据治理 | 数据服务",
     0.060, 1693),
    ("腾讯云控制台-切换登录方式(38 条那类)",
     "腾讯云 | 控制台 | 腾讯云可观测平台 | 搜索云产品、资源与API | 切换登录方式 | 子用户登录 | 登录方式全新升级，支持子用户名 | 告警管理",
     0.049, 4623),
    ("腾讯云控制台-子用户登录",
     "控制台 | 中间件监控 | Mysql数据库-CPU使用率 | 切换登录方式 | 子用户登录 | 登录方式全新升级 | 报表管理 | 全景监控",
     0.052, 3100),
    ("腾讯云-远程协助浮层(今日实测)",
     "登录/注册 | 远程协助本机 | 为了安全，收起该提示请先登录账号 | 验证码 | 对象存储 4xx状态码 | 搜索/连接设备 | 超级会员",
     0.0626, 1657),
]

# 真登录页（不该被误伤）
REAL_LOGIN = [
    ("用户名+密码表单", "用户名 密码 记住我 忘记密码 登 录", 320, 0.012),
    ("请输入提示", "欢迎登录 请输入用户名 请输入密码 登录", 300, 0.015),
    ("扫码登录页", "扫码登录 手机号登录 请使用微信扫码", 180, 0.010),
    ("验证码登录(稀疏)", "手机号 验证码 获取验证码 登 录", 200, 0.011),
    ("英文登录页", "Sign in  Username  Password  Forgot password", 260, 0.013),
]


def main() -> int:
    # ---- 1. 历史真实误报样本 ----
    for name, ocr, edge, colors in REAL_FP:
        hit, why = verdict(ocr, edge, colors)
        check(f"历史误报不判登录：{name}", hit is None, f"实际命中 {hit!r} / 忽略原因 {why[:34]!r}")

    # ---- 2. 真登录页仍要判出来 ----
    for name, ocr, colors, edge in REAL_LOGIN:
        hit, why = verdict(ocr, edge, colors)
        check(f"真登录页仍判登录：{name}", bool(hit), f"实际 {hit!r}")

    # ---- 3. 优先级：表单强提示 > 反向特征 ----
    hit, why = verdict("退出登录 修改密码 | 请输入密码 登录", 0.05)
    check("表单强提示优先于反向特征（改密码页也算登录表单）", hit == "请输入密码",
          f"实际 {hit!r}")
    hit, _ = verdict("退出登录 修改密码 登录", 0.01)
    check("只有反向特征+登录字样 -> 不判（已登录状态）", hit is None, f"实际 {hit!r}")

    # ---- 4. 弱判据的稀疏要求 ----
    hit, why = verdict("密码 登录", 0.08)
    check("弱判据+内容丰富 -> 不判登录", hit is None and "内容丰富" in why, f"实际 {hit!r}/{why[:24]!r}")
    hit, _ = verdict("密码 登录", 0.01)
    check("弱判据+画面稀疏 -> 判登录", bool(hit), f"实际 {hit!r}")
    hit, _ = verdict("登录 验证码 扫码", 0.09)
    check("扫码登录判据+内容丰富 -> 不判", hit is None, f"实际 {hit!r}")

    no_sparse = dict(CFG, login_weak_need_sparse=False)
    hit, _ = verdict("密码 登录", 0.08, cfg=no_sparse)
    check("关掉 login_weak_need_sparse 后回到旧行为", bool(hit), f"实际 {hit!r}")

    no_neg = dict(CFG, login_negative_check=False)
    hit, _ = verdict("退出登录 修改密码 登录", 0.06, cfg=no_neg)
    check("只关反向特征：弱判据被稀疏护栏兜住（双重保护）", hit is None, f"实际 {hit!r}")
    both_off = dict(CFG, login_negative_check=False, login_weak_need_sparse=False)
    hit, _ = verdict("退出登录 修改密码 登录", 0.06, cfg=both_off)
    check("两个开关都关：旧误报复现（证明两处收紧都生效）", bool(hit), f"实际 {hit!r}")

    # ---- 5. match_login 兼容旧签名 ----
    check("match_login 旧签名仍可用",
          detect.match_login("用户名 密码 登录") is not None
          and detect.match_login("退出登录 修改密码 首页概览") is None)

    # ---- 6. analyze_screen 集成：加入 login_ignored 指标不报错 ----
    tmp_img = Image.new("RGB", (400, 300), (250, 250, 250))
    res = detect.analyze_screen(tmp_img, 1, dict(CFG, blank_std_threshold=0.0),
                                baseline=None, run_ocr=False, prev_gray=None)
    check("analyze_screen 正常返回（不影响既有判定）", res is not None and res.index == 1,
          f"实际 anomaly={res.anomaly}")

    # ---- 7. 历史记录整体回放（有 shots 数据时）----
    total = flagged = 0
    for rec_path in sorted((BASE / "shots").glob("*/*/record.json")):
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for s in (rec.get("screens") or []):
            if s.get("status") != "login":
                continue
            total += 1
            m = {k: v for k, v in (s.get("metrics") or {}).items()
                 if k in ("edge_density", "unique_colors", "std", "mean")}
            hit, _ = detect.login_verdict(s.get("ocr") or "", m, CFG)
            if hit:
                flagged += 1
    if total:
        check(f"历史 {total} 条 login 记录回放：误报清零",
              flagged == 0, f"实际仍有 {flagged} 条判登录")
    else:
        print("(跳过历史回放：没有 shots 记录)")

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
