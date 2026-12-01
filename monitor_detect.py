# -*- coding: utf-8 -*-
"""
monitor_detect.py — 单屏画面异常检测

负责判断一块屏幕的画面是否属于以下异常：
  no_page      黑屏 / 无信号 / 完全没有画面
  blank        空白页（纯色、无任何内容）
  login        登录页（出现用户名 / 密码输入提示）
  crash        崩溃页 / 报错页 / 浏览器错误页
  low_content  内容缺失（相对该屏历史基线，内容量骤降，疑似未加载）

检测手段：
  1. 像素统计：均值 / 标准差 / 边缘密度 / 颜色数  -> 判断空白、黑屏、内容缺失
  2. 离线 OCR （RapidOCR）：识别文字 -> 判断登录页、崩溃页
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field, asdict

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# ----------------------------------------------------------------------------
# 异常类型
# ----------------------------------------------------------------------------
NO_PAGE = "no_page"
BLANK = "blank"
LOGIN = "login"
CRASH = "crash"
LOW_CONTENT = "low_content"
CAPTURE_FAIL = "capture_fail"
BIG_CHANGE = "big_change"
FULLSCREEN = "fullscreen"
SCROLL_STUCK = "scroll_stuck"   # 滑动测试失败：滚轮交互无视觉响应

TYPE_LABEL = {
    NO_PAGE: "无画面 / 黑屏",
    BLANK: "空白页面",
    LOGIN: "登录页面（要求输入用户名密码）",
    CRASH: "崩溃 / 报错页面",
    LOW_CONTENT: "页面内容缺失（疑似未加载）",
    CAPTURE_FAIL: "截图采集失败",
    BIG_CHANGE: "画面变化超过阈值",
    FULLSCREEN: "页面进入全屏（应为窗口模式）",
    SCROLL_STUCK: "页面无法滑动（滚轮交互无响应）",
}

TYPE_COLOR = {
    NO_PAGE: (230, 60, 60),
    BLANK: (230, 130, 30),
    LOGIN: (220, 40, 140),
    CRASH: (200, 30, 30),
    LOW_CONTENT: (200, 160, 20),
    CAPTURE_FAIL: (150, 60, 200),
    BIG_CHANGE: (180, 60, 210),
    FULLSCREEN: (210, 90, 30),
    SCROLL_STUCK: (190, 60, 130),
}

# ----------------------------------------------------------------------------
# 关键词表
# ----------------------------------------------------------------------------
# 登录页：强特征（出现即高度可疑）
LOGIN_STRONG = [
    "密码", "密码", "password", "passwd", "用户名", "username",
    "请输入账号", "请输入帐号", "请输入用户名", "请输入密码",
    "记住我", "忘记密码", "扫码登录", "手机号登录", "验证码登录",
]

# 登录页：动作特征
LOGIN_ACTION = [
    "登录", "登陆", "login", "log in", "sign in", "signin", "sign-in",
    "sso", "认证", "授权登录", "同意并登录",
]

# 登录页：**反向特征**——出现这些说明页面已经处于「已登录」状态，或只是控制台/客户端的
# 提示条文案，不能因为画面上出现「登录 / 密码」字样就判成登录页。
# 背景（2026-09-21）：历史 139 条 login 告警全是误报，根因就是这两类文案——
#   · 已登录用户菜单里的「修改密码」「退出登录」（87 条 走"密码 + 登录"）
#   · 「切换登录方式 / 子用户登录 / 登录方式全新升级」——当时以为只是控制台提示条
#     （38 条），**实际那批画面正是登录弹窗**（会话过期后浮在业务页面之上）。
#     把它们放进反向特征导致真登录页被误杀：2026-11-26 左2上/中/下三屏登录弹窗
#     漏告警的根因——OCR 命中"切换登录方式"→ 被判"疑似已登录状态"→ 忽略。
# 真实登录页不会出现「退出登录」「修改密码」这类只有登录后才有的操作入口，
# 所以反向特征只保留这一类；登录页专属词移到 LOGIN_PAGE_ONLY（正向）。
LOGIN_NEGATIVE = [
    "退出登录", "退出登陆", "修改密码", "更换密码", "个人信息", "个人二维码",
    "sign out", "logout", "log out",
]

# 登录页：**专属词**——只会出现在登录页 / 登录弹窗（会话过期时浮在业务页面之上），
# 已登录的业务控制台不会显示这些文案。命中即判登录（弹窗式登录：背景是业务大盘、
# 画面内容丰富，不受「画面稀疏」限制；若同时出现「退出登录」等真已登录特征则仍忽略）。
LOGIN_PAGE_ONLY = [
    "子用户登录", "子账号登录", "切换登录方式", "切换登陆方式",
    "登录方式全新升级", "登录方式升级", "企业微信子用户登录",
    "返回原登录方式",
]

# 登录页：**表单强提示**——出现即视为登录/认证表单（最高优先级，反向特征不否决）
LOGIN_FORM_HINTS = ["请输入密码", "请输入用户名", "请输入账号", "请输入帐号",
                    "请输入用户", "密码不能为空", "请输入验证码",
                    # 2026-11-12 补充：常见中文登录页文案（都是输入框 placeholder/校验提示，
                    # 不会出现在已登录的业务控制台里，避免误报）
                    "请输入登录密码", "请输入您的密码", "请输入手机号",
                    "请输入工号", "请输入身份", "账号或密码", "用户名或密码"]

# 崩溃 / 报错页：高精度短语（避免误报，不使用泛化的“错误/error”）
CRASH_KEYWORDS = [
    "无法访问此网站", "无法访问此页面", "网页无法正常运作", "无法打开此页面",
    "this site can't be reached", "this site can’t be reached",
    "err_connection", "err_name_not_resolved", "err_timed_out",
    "502 bad gateway", "503 service unavailable", "504 gateway",
    "internal server error", "bad gateway", "service unavailable",
    "http error 5", "http error 4",
    "aw, snap", "aw snap",
    "页面不存在", "找不到页面", "404 not found",
    "whitelabel error page", "application error", "server error",
    "应用程序错误", "程序无响应", "已停止工作", "遇到问题需要关闭",
    "你的电脑遇到问题", "your pc ran into a problem", "critical_process_died",
    "蓝屏",
    # 浏览器崩溃页（Chrome「喔唷，崩溃啦！」/ Edge / Firefox，中英文）
    # 注意：OCR 可能把「喔唷」识成「喔啃」、「重新加载」识成「里新加载」，
    # 所以别依赖完整句子，用「崩溃啦」这类稳定子串兜底。
    "崩溃啦", "页面崩溃", "标签页崩溃", "此页无响应", "网页崩溃",
    "显示此网页时出了点问题", "此网页时出了点问题",
    "your tab just crashed", "your tab crashed",
    # 大屏 / 视频处理器常见无信号提示
    "无信号", "no signal", "请检查信号线", "未检测到信号", "输入信号",
    "signal not detected", "out of range", "无视频输入",
    # 其他
    "系统异常", "服务不可用", "网关错误", "连接超时", "网络连接错误",
    "connection refused", "connection timed out",
]


def _norm(text: str) -> str:
    """归一化 OCR 文本，便于关键词匹配。"""
    if not text:
        return ""
    t = text.lower()
    # 全角转半角
    out = []
    for ch in t:
        code = ord(ch)
        if code == 0x3000:
            code = 32
        elif 0xFF01 <= code <= 0xFF5E:
            code -= 0xFEE0
        out.append(chr(code))
    t = "".join(out)
    # 去掉常见分隔符，避免 "密 码" 之类断字
    for ch in " \t\r\n:：|_-.·[]()（）/\\'\"":
        t = t.replace(ch, "")
    return t


def _compact(text: str) -> str:
    """去掉空白后的小写文本（保留符号），用于短语匹配。"""
    return "".join(text.lower().split())


# ----------------------------------------------------------------------------
# OCR 引擎（惰性加载，进程内复用）
# ----------------------------------------------------------------------------
_ocr_lock = threading.Lock()
_ocr_engine = None
_ocr_error = None
_dll_handles = []

# OCR 参数：关闭方向分类、限制检测边长、加大识别批大小；并只识别面积最大的
# 前 N 个文本块（大屏巡检只关心“登录 / 密码 / 报错”这类大字，小字无需识别），
# 这样单屏耗时可以从 ~20s 降到 ~6s。
OCR_MAX_BOXES = 140


def _register_dll_dirs() -> None:
    """把运行库目录加入 DLL 搜索路径。

    onnxruntime 的扩展模块依赖 vcruntime140_1.dll 等运行库，
    在部分 Windows（如 Win10 1909 未装新版 VC++ 运行库）上会加载失败。
    """
    try:
        import sys
        from pathlib import Path as _P

        cands = []
        exe_dir = _P(sys.executable).resolve().parent
        cands += [exe_dir, exe_dir.parent]
        for p in list(sys.path):
            if not p:
                continue
            b = _P(p)
            cands += [b, b / "onnxruntime" / "capi", b / "onnxruntime"]
        for c in cands:
            try:
                if c.is_dir():
                    h = os.add_dll_directory(str(c))
                    _dll_handles.append(h)
            except Exception:
                continue
    except Exception:
        pass


def get_ocr_engine():
    """惰性初始化 RapidOCR；失败则返回 None（此时仅靠像素统计判断）。"""
    global _ocr_engine, _ocr_error
    if _ocr_engine is not None or _ocr_error is not None:
        return _ocr_engine
    with _ocr_lock:
        if _ocr_engine is not None or _ocr_error is not None:
            return _ocr_engine
        _register_dll_dirs()
        try:
            from rapidocr_onnxruntime import RapidOCR

            try:
                _ocr_engine = RapidOCR(
                    use_angle_cls=False,
                    det_model_path=None,
                    det_limit_side_len=1280,
                    det_limit_type="max",
                    rec_model_path=None,
                    rec_batch_num=16,
                )
            except Exception:
                # 参数结构随版本变化时退回默认配置
                _ocr_engine = RapidOCR()
        except Exception as exc:  # pragma: no cover - 环境相关
            _ocr_error = str(exc)
            _ocr_engine = None
    return _ocr_engine


def _join_result(result) -> str:
    if not result:
        return ""
    parts = []
    for item in result:
        try:
            parts.append(str(item[1]))
        except Exception:
            continue
    return " | ".join(parts)


def _ocr_capped(engine, arr: np.ndarray, max_boxes: int) -> str:
    """只对面积最大的前 max_boxes 个文本块做识别。"""
    img = engine.load_img(arr)
    dt_boxes, _ = engine.text_detector(img)
    if dt_boxes is None or len(dt_boxes) < 1:
        return ""
    dt_boxes = engine.sorted_boxes(dt_boxes)
    if len(dt_boxes) > max_boxes:
        areas = []
        for box in dt_boxes:
            pts = np.asarray(box, dtype=np.float32)
            w = max(np.linalg.norm(pts[0] - pts[1]), np.linalg.norm(pts[2] - pts[3]))
            h = max(np.linalg.norm(pts[0] - pts[3]), np.linalg.norm(pts[1] - pts[2]))
            areas.append(float(w * h))
        keep = sorted(np.argsort(np.asarray(areas))[::-1][:max_boxes].tolist())
        dt_boxes = dt_boxes[keep]
    crops = engine.get_crop_img_list(img, dt_boxes)
    rec_res, _ = engine.text_recognizer(crops)
    boxes, recs = engine.filter_boxes_rec_by_score(dt_boxes, rec_res)
    return " | ".join(str(r[0]) for r in recs)


def ocr_text(image: Image.Image, max_boxes: int = OCR_MAX_BOXES) -> str:
    """对图像做 OCR，返回拼接后的文本；引擎不可用时返回空串。"""
    engine = get_ocr_engine()
    if engine is None:
        return ""
    arr = np.asarray(image.convert("RGB"))
    if max_boxes and max_boxes > 0:
        try:
            return _ocr_capped(engine, arr, int(max_boxes))
        except Exception:
            pass
    try:
        result, _ = engine(arr)
    except Exception:
        return ""
    return _join_result(result)


# ----------------------------------------------------------------------------
# 检测结果
# ----------------------------------------------------------------------------
@dataclass
class ScreenResult:
    index: int
    anomaly: str | None = None
    detail: str = ""
    metrics: dict = field(default_factory=dict)
    text: str = ""

    @property
    def ok(self) -> bool:
        return self.anomaly is None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Anomaly:
    """一条需要告警的异常。"""

    screen_index: int
    kind: str
    detail: str
    crop: Image.Image | None = None

    @property
    def label(self) -> str:
        return TYPE_LABEL.get(self.kind, self.kind)


# ----------------------------------------------------------------------------
# 像素统计
# ----------------------------------------------------------------------------
def frame_signature(image: Image.Image) -> str:
    """画面的快速指纹（降采样灰度 MD5）。

    用来判断「画面是不是一直没变」：如果连续多轮完全相同，说明要么画面真的
    静止不动，要么 VNC 根本没在推送新帧（曾因为最小化导致冻结 59 轮）。
    """
    import hashlib

    small = image.convert("L").resize((160, 90), Image.BILINEAR)
    return hashlib.md5(small.tobytes()).hexdigest()


def _diff_ratio(grayscale_small: np.ndarray, prev_small: np.ndarray, gray_threshold: int = 8) -> float:
    """两张同尺寸灰度小图的变化像素占比。

    灰度差 > gray_threshold 视为「该像素变了」；返回变化像素的比例。
    小图比较（160×90）既抗噪又快，一张 11520×1080 的大图也只要几毫秒。
    """
    if grayscale_small.shape != prev_small.shape:
        return 1.0  # 尺寸都不一致，视为完全变化
    changed = np.abs(grayscale_small.astype(np.int16) - prev_small.astype(np.int16)) > gray_threshold
    return float(changed.mean())


def image_metrics(image: Image.Image) -> dict:
    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    gray = (
        0.299 * rgb[:, :, 0].astype(np.float32)
        + 0.587 * rgb[:, :, 1].astype(np.float32)
        + 0.114 * rgb[:, :, 2].astype(np.float32)
    )

    mean = float(gray.mean())
    std = float(gray.std())
    dark_ratio = float((gray < 20).mean())

    # 边缘密度：梯度幅值超过阈值的像素占比（衡量“画面信息量”）
    gx = np.abs(np.diff(gray, axis=1))[:-1, :]
    gy = np.abs(np.diff(gray, axis=0))[:, :-1]
    grad = gx + gy
    edge_density = float((grad > 25).mean())

    # 颜色丰富度（降采样加速）
    small = np.asarray(image.convert("RGB").resize((192, 108), Image.BILINEAR))
    unique_colors = int(len(np.unique(small.reshape(-1, 3), axis=0)))

    # 降采样灰度小图：缓存下来供「画面变化检测」做帧间比较
    gray_small = np.asarray(image.convert("L").resize((160, 90), Image.BILINEAR), dtype=np.uint8)

    return {
        "mean": round(mean, 2),
        "std": round(std, 2),
        "dark_ratio": round(dark_ratio, 4),
        "edge_density": round(edge_density, 5),
        "unique_colors": unique_colors,
        "size": image.size,
        "gray_small": gray_small,
    }


# ----------------------------------------------------------------------------
# 关键词判断
# ----------------------------------------------------------------------------
def login_verdict(text: str, metrics: dict | None = None,
                  cfg: dict | None = None) -> tuple:
    """判断是否为登录页，返回 (命中的特征 或 None, 被忽略的原因 或 "")。

    收紧规则（2026-09-21，针对历史 139 次误报）：
      1. 「请输入密码/用户名…」表单强提示 -> 直接判登录（最高优先级）；
      2. 命中反向特征（退出登录 / 修改密码 …）-> 说明页面已登录，忽略本次命中；
      3. 弱判据（单独的"密码 + 登录"、或"登录 + 验证码/扫码"）额外要求画面
         **内容稀疏**（真登录页是少内容的大表单；业务仪表盘 edge_density 明显更高）。

    修正（2026-11-26）：新增「登录页专属词」规则 ⓪——「子用户登录 / 切换登录方式 /
    登录方式全新升级」等只出现在登录页/登录弹窗（会话过期浮在业务页之上），
    命中即判登录。原 2026-09-21 版把它们当反向特征，导致真登录弹窗被误杀
    （左2上/中/下三屏漏告警的根因）。弹窗式登录背景内容丰富，不受规则 3 的稀疏限制。
    """
    cfg = cfg or {}
    t = _norm(text)
    if not t:
        return None, ""
    strong = [k for k in LOGIN_STRONG if _norm(k) in t]
    action = [k for k in LOGIN_ACTION if _norm(k) in t]
    m = metrics or {}

    # ① 表单强提示：最可靠
    for k in LOGIN_FORM_HINTS:
        if _norm(k) in t:
            return k, ""

    # ⓪ 登录页专属词：登录弹窗/登录流程页特有文案（如腾讯云会话过期弹「子用户登录」）。
    #    已登录的业务控制台不会显示；若画面同时有「退出登录」等真已登录特征，
    #    以已登录为准（防止极端巧合）。
    page_only = [k for k in LOGIN_PAGE_ONLY if _norm(k) in t]
    if page_only and not any(_norm(k) in t for k in ("退出登录", "退出登陆",
                                                     "log out", "logout", "sign out")):
        return page_only[0], ""

    has_user = any(k in t for k in ("用户名", "username", "账号", "帐号", "手机号", "邮箱"))
    has_pwd = any(k in t for k in ("密码", "password", "passwd"))

    def _sparse_ok() -> tuple:
        """弱判据要求画面稀疏（真登录页内容少）。"""
        if not cfg.get("login_weak_need_sparse", True):
            return True, ""
        edge = m.get("edge_density")
        if edge is None:
            return True, ""
        limit = float(cfg.get("login_weak_edge_max", 0.03))
        if float(edge) > limit:
            return False, ("画面内容丰富（边缘密度 %.4f > %.4f），不像登录表单页"
                           % (float(edge), limit))
        return True, ""

    # ①.5 表单三件套（用户名 + 密码 + 登录动作）且画面稀疏 —— 视为强证据，
    #     **不受下面的反向特征否决**。真登录页就是这种「少内容 + 三件套」；
    #     已登录的腾讯云控制台虽然也有这些字样，但画面内容丰富，_sparse_ok
    #     会拦下，继续走反向特征忽略，不会重现历史那批误报。
    if has_user and has_pwd and action:
        ok, why = _sparse_ok()
        if ok:
            return "用户名+密码+登录动作（登录表单）", ""

    # ② 反向特征：已登录状态 / 控制台提示条
    if cfg.get("login_negative_check", True):
        neg = [k for k in LOGIN_NEGATIVE if _norm(k) in t]
        if neg:
            return None, "疑似已登录状态（出现 %s）" % "、".join(sorted(set(neg))[:3])

    # ③ 用户名 + 密码：典型登录表单（内容较多时也认，但上面已被反向特征挡过）
    if has_user and has_pwd:
        return f"用户名+密码（{', '.join(sorted(set(strong)))[:60]}）", ""

    # ④ 密码类强特征 + 登录动作：弱判据，要求画面稀疏
    if has_pwd and action:
        ok, why = _sparse_ok()
        return (f"{', '.join(sorted(set(strong)))[:40]} + {action[0]}", "") if ok else (None, why)

    # ⑤ 登录动作 + 验证码/扫码/手机号：最弱判据，要求画面稀疏
    if action and any(k in t for k in ("验证码", "扫码", "手机号", "动态口令", "认证码")):
        ok, why = _sparse_ok()
        return (f"{action[0]} + 验证码/扫码", "") if ok else (None, why)

    return None, ""


def match_login(text: str) -> str | None:
    """命中登录页特征则返回命中的关键词（兼容旧调用，不带画面指标）。"""
    hit, _why = login_verdict(text)
    return hit


def match_crash(text: str) -> str | None:
    """命中崩溃/报错页特征则返回命中的关键词。"""
    if not text:
        return None
    t = _norm(text)
    low = _compact(text)
    for k in CRASH_KEYWORDS:
        nk = _norm(k)
        if not nk:
            continue
        if nk in t or nk in low:
            return k
    return None


# ----------------------------------------------------------------------------
# 单屏分析
# ----------------------------------------------------------------------------
def analyze_screen(
    image: Image.Image,
    index: int,
    cfg: dict,
    baseline: float | None = None,
    run_ocr: bool = True,
    prev_gray: np.ndarray | None = None,
) -> ScreenResult:
    """分析一块屏幕。cfg 为 detection 配置段。

    prev_gray 传入上一轮的降采样灰度小图（metrics["gray_small"]）时，
    会额外做「画面变化检测」：变化比例超过 detection.change_ratio_threshold
    （默认 0.30）判为 BIG_CHANGE 异常。
    """
    m = image_metrics(image)
    text = ocr_text(image, int(cfg.get("ocr_max_boxes", OCR_MAX_BOXES))) if run_ocr else ""

    std_th = float(cfg.get("blank_std_threshold", 6.0))
    dark_mean_th = float(cfg.get("blank_mean_dark_threshold", 25.0))
    min_edge = float(cfg.get("min_edge_density", 0.0035))
    min_colors = int(cfg.get("min_unique_colors", 120))
    content_ratio = float(cfg.get("content_ratio_threshold", 0.35))
    baseline_min = int(cfg.get("baseline_min_samples", 6))
    change_ratio_th = float(cfg.get("change_ratio_threshold", 0.70))

    # 画面变化比例（无论后续判什么，都先算出来放进 metrics，报表和问答都能用）
    change_ratio = None
    if prev_gray is not None:
        try:
            change_ratio = _diff_ratio(m["gray_small"], prev_gray)
        except Exception:
            change_ratio = None
    if change_ratio is not None:
        m["change_ratio"] = round(change_ratio, 4)
        m["prev_gray"] = prev_gray

    res = ScreenResult(index=index, metrics=m, text=text)

    def mark(kind: str, detail: str) -> ScreenResult:
        res.anomaly = kind
        res.detail = detail
        return res

    # ---- 1. 无画面 / 黑屏 -------------------------------------------------
    if m["std"] < std_th and m["mean"] < dark_mean_th:
        return mark(
            NO_PAGE,
            f"整屏近乎纯黑（亮度均值 {m['mean']}，标准差 {m['std']}），判定为无信号 / 黑屏",
        )
    # 接近纯黑 + 几乎无边缘细节 —— 与第 3 条的「近白兜底」对称，别漏了黑这一侧。
    # 实测（2026-09-23）：VNC 会话断掉后抓到的是**近黑帧**（mean≈25.2、std≈6.5、
    # edge≈0.0022），只差一点点跨不过上面「std<6 且 mean<25」的纯黑门槛，于是掉进
    # 第 5 条的 low_content（相对历史基线）——而 low_content **不在**
    # auto_refresh.kinds 里，不会自动刷新，真黑屏就永远恢复不了，只能一直报
    # 「内容缺失」。这里放宽到「近黑 + 极低信息量」一并按黑屏处理，
    # 才能走进 auto_refresh 的 no_page 分支（F5 → Ctrl+R）。
    black_std_th = float(cfg.get("blank_black_std_threshold", 12.0))
    black_mean_th = float(cfg.get("blank_black_mean_threshold", 45.0))
    if (m["std"] < black_std_th and m["mean"] < black_mean_th
            and m["edge_density"] < min_edge):
        return mark(
            NO_PAGE,
            f"整屏接近纯黑且几乎没有内容（亮度均值 {m['mean']}，标准差 {m['std']}，"
            f"边缘密度 {m['edge_density']}），判定为无信号 / 黑屏",
        )

    # ---- 2. 崩溃 / 报错页（文字特征优先于像素特征） -----------------------
    # 崩溃页往往是「大片留白 + 一小撮报错文字」（如 Chrome「喔唷，崩溃啦！」），
    # 像素统计上跟空白页/内容缺失很像。这里先按文字定性，标签才准确，
    # 也才能走进 auto_refresh 的 crash 分支自动刷新。
    hit = match_crash(text)
    if hit:
        return mark(CRASH, f"识别到报错页面关键字：{hit}")

    # ---- 3. 空白页（纯色，或大面积留白且几乎无内容） ----------------------
    white_std_th = float(cfg.get("blank_white_std_threshold", 12.0))
    white_mean_th = float(cfg.get("blank_white_mean_threshold", 235.0))
    if m["std"] < std_th:
        return mark(
            BLANK,
            f"整屏颜色高度单一（标准差 {m['std']}，均值 {m['mean']}，颜色数 {m['unique_colors']}），判定为空白页",
        )
    # 接近纯白 + 几乎无边缘细节 —— 实质就是白屏。std 只要略高于阈值（如崩溃页
    # 残留几个文字像素，std≈8）就会漏判，随后掉进 low_content 而错过自动刷新，
    # 所以这里放宽到「近白 + 极低信息量」一并按白屏处理。
    if (m["std"] < white_std_th and m["mean"] > white_mean_th
            and m["edge_density"] < min_edge):
        return mark(
            BLANK,
            f"整屏接近纯白且几乎没有内容（亮度均值 {m['mean']}，标准差 {m['std']}，"
            f"边缘密度 {m['edge_density']}），判定为空白页",
        )

    # ---- 4. 登录页 --------------------------------------------------------
    hit, login_ignored = login_verdict(text, m, cfg)
    if hit:
        return mark(LOGIN, f"识别到登录表单特征：{hit}")
    if login_ignored:
        m["login_ignored"] = login_ignored     # 记进指标，报表里能看到为何没判登录

    # ---- 4.5 画面变化超过阈值（与上一轮对比） -----------------------------
    # 排在黑屏 / 空白之后：若画面切换成了黑屏 / 空白，先报更严重的异常；
    # 但变化比例已算入 metrics，告警和报表里都能看到具体数值。
    if change_ratio is not None and change_ratio > change_ratio_th:
        return mark(
            BIG_CHANGE,
            f"画面相对上一轮变化 {change_ratio * 100:.1f}%，超过阈值 "
            f"{change_ratio_th * 100:.0f}%，疑似内容被切换 / 改动",
        )

    # ---- 4.6 页面进入全屏（仅对配置了 fullscreen_check 的屏生效） ---------
    # 实测（rs10/151.14）：窗口模式时顶部 100px 是亮色浏览器地址栏（亮度~239），
    # 全屏时顶部是页面自己的深色背景（亮度~27）。亮度阈值取中值即可稳定区分。
    if cfg.get("fullscreen_check"):
        top = np.asarray(image.convert("L").crop((0, 0, image.width, 100)), dtype=np.float32)
        top_mean = float(top.mean())
        th = float(cfg.get("fullscreen_top_brightness", 120))
        m["fullscreen_top"] = round(top_mean, 1)
        if top_mean < th:
            return mark(
                FULLSCREEN,
                f"页面疑似进入全屏（顶部亮度 {top_mean:.0f} < {th:.0f}，"
                f"窗口模式下顶部应为亮色浏览器地址栏）",
            )

    # ---- 5. 内容缺失（相对历史基线） -------------------------------------
    if baseline is not None and baseline > 0 and m["edge_density"] < baseline * content_ratio:
        return mark(
            LOW_CONTENT,
            f"画面信息量骤降（边缘密度 {m['edge_density']}，历史基线 {round(baseline, 5)}，"
            f"低于基线 {int(content_ratio * 100)}%），疑似页面未加载 / 被清空",
        )

    if m["edge_density"] < min_edge and m["unique_colors"] < min_colors:
        return mark(
            LOW_CONTENT,
            f"画面内容过少（边缘密度 {m['edge_density']}，颜色数 {m['unique_colors']}），疑似页面未加载",
        )

    del baseline_min
    return res


# ----------------------------------------------------------------------------
# 整屏切分与批量分析
# ----------------------------------------------------------------------------
def split_screens(image: Image.Image, count: int, screen_size=None) -> list[Image.Image]:
    """把 VNC 大图按横向均分为 count 块屏幕。"""
    w, h = image.size
    if screen_size:
        sw, sh = screen_size
        # 优先按已知单屏分辨率切分，保证与原屏一一对应
        if sw > 0 and sw * count <= w + sw and sh <= h:
            return [image.crop((i * sw, 0, min((i + 1) * sw, w), h)) for i in range(count)]
    step = w / float(count)
    return [image.crop((int(i * step), 0, int((i + 1) * step), h)) for i in range(count)]


# ----------------------------------------------------------------------------
# 标注：给异常屏画框，方便在钉钉里一眼看到
# ----------------------------------------------------------------------------
def annotate(crop: Image.Image, anomaly: Anomaly, screen_total: int) -> Image.Image:
    img = crop.convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)
    color = TYPE_COLOR.get(anomaly.kind, (255, 0, 0))

    banner_h = max(48, int(h * 0.075))
    draw.rectangle([0, 0, w, banner_h], fill=color)
    draw.rectangle([0, 0, w - 1, h - 1], outline=color, width=8)

    text = f"屏 {anomaly.screen_index}/{screen_total}  {anomaly.label}"
    font = _load_font(max(20, int(banner_h * 0.5)))
    draw.text((14, banner_h * 0.18), text, fill=(255, 255, 255), font=font)
    return img


def _load_font(size: int):
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def build_alert_image(
    full_image: Image.Image,
    anomalies: list[Anomaly],
    screen_total: int,
    max_width: int = 1600,
) -> Image.Image:
    """生成告警用拼图：把出问题的屏幕横向拼在一起并标注。"""
    crops = []
    for a in anomalies:
        if a.crop is None:
            continue
        crops.append(annotate(a.crop, a, screen_total))
    if not crops:
        base = full_image.convert("RGB")
    elif len(crops) == 1:
        base = crops[0]
    else:
        tw = max(c.width for c in crops)
        th = sum(c.height for c in crops)
        base = Image.new("RGB", (tw, th), (0, 0, 0))
        y = 0
        for c in crops:
            base.paste(c, (0, y))
            y += c.height

    if base.width > max_width:
        ratio = max_width / float(base.width)
        base = base.resize((max_width, max(1, int(base.height * ratio))), Image.LANCZOS)
    return base


OK_COLOR = (30, 160, 90)


def build_change_compare(crop_img: Image.Image, prev_gray, ratio: float, tile_w: int = 360) -> Image.Image:
    """生成「上一轮 vs 本轮」对比图（画面变化告警用）。

    prev_gray 是上一轮的降采样灰度小图（160×90），放大后作为左图；
    本轮取彩色截图缩到同尺寸作为右图，一眼看出哪里变了。
    """
    prev = Image.fromarray(np.asarray(prev_gray, dtype=np.uint8)).convert("RGB")
    cur = crop_img.convert("RGB")
    th = int(tile_w * prev.height / prev.width)
    prev = prev.resize((tile_w, th), Image.BILINEAR)
    cur = cur.resize((tile_w, th), Image.BILINEAR)

    gap, banner = 12, 40
    W = tile_w * 2 + gap * 3
    H = banner + th + gap
    canvas = Image.new("RGB", (W, H), (14, 14, 18))
    d = ImageDraw.Draw(canvas)
    font = _load_font(24)
    d.text((gap, 8), f"上一轮（灰度快照）", fill=(255, 200, 80), font=font)
    d.text((gap * 2 + tile_w, 8), f"本轮（变化 {ratio * 100:.1f}%）", fill=(120, 220, 140), font=font)
    canvas.paste(prev, (gap, banner))
    canvas.paste(cur, (gap * 2 + tile_w, banner))
    return canvas


def build_wall_report(
    crops: list[Image.Image],
    results: list["ScreenResult"],
    cols: int = 3,
    tile_width: int = 1280,
    max_width: int = 1600,
    when: str = "",
) -> Image.Image:
    """生成「整面大屏状态一览」图：所有屏按网格排布，每屏上方标注状态。

    正常屏标绿色 OK，异常屏标对应颜色的问题类型，用于人工查看/定期汇报。
    """
    n = len(crops)
    if n == 0:
        return Image.new("RGB", (640, 360), (20, 20, 20))
    cols = max(1, min(cols, n))
    rows = (n + cols - 1) // cols

    sample = crops[0]
    tw = tile_width
    th = int(sample.height * tw / sample.width)
    banner = 44
    gap = 8
    header = 64 if when else 0

    W = cols * tw + (cols + 1) * gap
    H = header + rows * (th + banner) + (rows + 1) * gap
    canvas = Image.new("RGB", (W, H), (14, 14, 18))
    draw = ImageDraw.Draw(canvas)

    if header:
        draw.text((gap + 4, 12), when, fill=(235, 235, 235), font=_load_font(38))

    font = _load_font(30)
    for i, (crop, res) in enumerate(zip(crops, results)):
        r, c = divmod(i, cols)
        x = gap + c * (tw + gap)
        y = header + gap + r * (th + banner + gap)

        ok = res.anomaly is None
        color = OK_COLOR if ok else TYPE_COLOR.get(res.anomaly, (220, 60, 60))
        label = (
            f"屏 {i + 1}  ● 正常"
            if ok
            else f"屏 {i + 1}  ▲ {TYPE_LABEL.get(res.anomaly, res.anomaly)}"
        )

        draw.rectangle([x, y, x + tw, y + banner], fill=color)
        draw.text((x + 12, y + 6), label, fill=(255, 255, 255), font=font)
        tile = crop.convert("RGB").resize((tw, th), Image.LANCZOS)
        canvas.paste(tile, (x, y + banner))
        draw.rectangle([x, y, x + tw, y + banner + th], outline=color, width=3)

    if canvas.width > max_width:
        ratio = max_width / float(canvas.width)
        canvas = canvas.resize((max_width, int(canvas.height * ratio)), Image.LANCZOS)
    return canvas
