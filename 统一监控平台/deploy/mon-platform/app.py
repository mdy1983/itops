# -*- coding: utf-8 -*-
"""IT统一运维平台 — Web 门户

三类监控统一入口：展厅大屏 / 交换机 / 服务器
  * 数据：MySQL 库 mon_platform（设备台账 / 最新状态 / 指标历史 / 告警 / 截图索引 / 配置 / 账号）
  * 截图：服务器目录（默认 /data/mon-shots），按天分目录，保留 7 天
  * 可配置：/config 页面改阈值、启停、保留天数等；/devices 页面增删改设备；/users 管理账号
  * 鉴权：Flask session 登录，角色 admin（可改）/ viewer（只读）

启动：waitress-serve 或 python app.py（systemd 托管 mon-platform.service）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import urllib.parse
import urllib.request
import re
import secrets
import subprocess
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from functools import wraps

import pymysql
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template_string, request, send_from_directory,
                   session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import mon_alert
import mon_chart
import mon_cli
import mon_dns
import mon_bmcproxy
import mon_mfa as _mfa_mod
import mon_netmap
import mon_nginx
import mon_provision as prov
import mac_sync
import mon_traffic
import mon_vncplugin

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "conf", "config.json")

# --------------------------------------------------------------------------
# 配置：conf/config.json（连接信息、路径） + app_config 表（业务配置，可网页改）
# --------------------------------------------------------------------------
with open(CONF_PATH, encoding="utf-8") as _fh:
    FILE_CFG = json.load(_fh)

SHOTS_ROOT = FILE_CFG.get("shots_root", "/data/mon-shots")
DB_CFG = FILE_CFG["database"]
UPLOAD_TOKEN = FILE_CFG.get("upload_token", "")
SECRET_KEY = FILE_CFG.get("secret_key", "mon-platform-secret")
# 对外地址：钉钉卡片按钮里的确认链接必须用公网域名（内网 IP 手机点不开）
PLATFORM_URL = (FILE_CFG.get("platform_url") or "").rstrip("/")

# 设备接入通道（写采集器配置 + 重启 exporter）
prov.init(FILE_CFG.get("provision", {}))

DOMAIN_CN = {
    "exhibition": "展厅大屏",
    "switch": "交换机",
    "server": "服务器",
}
DOMAIN_ICON = {"exhibition": "🖥️", "switch": "🔀", "server": "🗄️"}
DOMAIN_SRC = {
    "exhibition": "采集：采集机 162.170 巡检上报（异常屏截图 + 每轮总览图）",
    "switch": "采集：SNMP → h3c-exporter :9116 → Prometheus",
    "server": "采集：BMC Redfish → bmc-exporter :9120 → Prometheus",
}
STATUS_CN = {"ok": "正常", "warn": "警告", "bad": "异常", "offline": "离线",
             "unknown": "未知", "acked": "已确认"}
STATUS_CLS = {"ok": "ok", "warn": "warn", "bad": "bad", "offline": "off",
              "unknown": "unk", "acked": "ok"}
ROLE_CN = {"admin": "管理员", "viewer": "只读用户"}

# 告警级别中文（alert_event.level）
LEVEL_CN = {"critical": "严重", "warn": "预警", "warning": "预警", "info": "提示"}

# 展厅异常类型中文（钉钉确认条目里的 kind）
ANOMALY_CN = {"blank": "白屏", "crash": "崩溃", "no_page": "无画面", "login": "登录页",
              "low_content": "内容缺失", "big_change": "画面变化", "fullscreen": "全屏",
              "scroll_stuck": "无法滑动", "capture_fail": "采集失败"}

# ---------------- 分页面修改权限 ----------------
# 管理员天然拥有全部权限；非管理员按 perms 字段（逗号分隔）决定可修改的页面域，
# 未勾选的页面仍可查看，但所有写操作在后端被拒（403）。
PERM_KEYS = ("exhibition", "switch", "server", "dns", "nginx", "vpn", "portal")
# 每个功能页面的权限级别："" = 无权限 / "r" = 只读 / "w" = 可修改
PERM_LEVELS = ("", "r", "w")
PERM_LEVEL_CN = {"": "无权限", "r": "只读", "w": "可修改"}
PERM_LEVEL_CLS = {"": "off", "r": "unk", "w": "ok"}
PERM_CN = {"exhibition": "展厅大屏", "switch": "交换机",
           "server": "服务器", "dns": "DNS 管理", "nginx": "Nginx 管理",
           "vpn": "VPN 管理", "portal": "平台跳转"}

# --------------------------------------------------------------------------
# 用户操作日志：行为分类（全中文）
# --------------------------------------------------------------------------
# 分类目录：登录与账号 / 展厅大屏 / 交换机 / 服务器 / DNS / Nginx / VPN /
#           平台跳转 / 告警处置 / 人工智能 / 审批流程 / 系统管理
OP_CATEGORY_CN = {
    "login": "登录与账号",
    "exhibition": "展厅大屏",
    "switch": "交换机管理",
    "server": "服务器管理",
    "dns": "DNS 管理",
    "nginx": "Nginx 管理",
    "vpn": "VPN 管理",
    "portal": "平台跳转",
    "alert": "告警处置",
    "ai": "人工智能助手",
    "oa": "审批与流程",
    "system": "系统管理",
    "other": "其他操作",
}

# 精确路径 → (分类, 动作)。key 为 "METHOD /path"；path 支持 <int> 占位。
OP_ROUTE_CN = {
    # ---- 系统管理 ----
    "GET /": ("system", "查看总览首页"),
    "GET /user-log": ("system", "查看用户操作日志"),
    "GET /shots": ("exhibition", "查看截图库"),
    "GET /shots/<path:rel>": ("exhibition", "查看截图文件"),
    "GET /vnc/<int:did>": ("exhibition", "打开网页 VNC 控制"),
    "GET /api/domain/devices": ("system", "查询设备列表"),
    "GET /api/health": ("system", "健康检查"),
    "GET /api/arp/live": ("switch", "查询 ARP 实时数据"),
    "GET /api/arp/status": ("switch", "查询 ARP 采集状态"),
    "GET /api/netmap": ("switch", "查询全网拓扑数据"),
    "GET /api/topo/node": ("switch", "查询拓扑节点数据"),
    # ---- 登录与账号 ----
    "POST /login": ("login", "使用密码登录"),
    "GET /login": ("login", "打开登录页"),
    "GET /login/dingtalk": ("login", "发起钉钉扫码登录"),
    "GET /login/dingtalk/callback": ("login", "钉钉授权回调"),
    "POST /login/dingtalk/callback": ("login", "钉钉登录回调（表单回投）"),
    "GET /logout": ("login", "退出登录"),
    "POST /password": ("login", "修改自己的密码"),
    "GET /password": ("login", "打开修改密码页"),
    "POST /mfa/<int:uid>/gen": ("login", "生成/重置 MFA 密钥"),
    "POST /mfa/<int:uid>/verify": ("login", "验证并启用 MFA"),
    "POST /mfa/<int:uid>/toggle": ("login", "开启或关闭 MFA"),
    "POST /mfa/unbind": ("login", "解绑信任设备"),
    "POST /users/dd_unbind": ("login", "解绑钉钉账号"),
    # ---- 账号管理（系统管理）----
    "GET /users": ("system", "查看账号管理"),
    "POST /users/add": ("system", "新增平台账号"),
    "POST /users/perms": ("system", "调整账号权限"),
    "POST /users/passwd": ("system", "重置账号密码"),
    "POST /users/toggle": ("system", "启用或停用账号"),
    "POST /users/delete": ("system", "删除平台账号"),
    "POST /users/dd_userid": ("system", "登记钉钉 userId"),
    "GET /mfa/<int:uid>": ("system", "查看 MFA 管理"),
    # ---- 设备管理 ----
    "GET /devices": ("system", "查看设备管理"),
    "POST /devices/regions/save": ("system", "保存区域交换机分配"),
    "POST /devices/add": ("system", "新增设备"),
    "POST /devices/update": ("system", "修改设备"),
    "POST /devices/toggle": ("system", "启用或停用设备"),
    "POST /devices/delete": ("system", "删除设备"),
    "POST /api/device/<int:did>/rename": ("system", "重命名设备"),
    "POST /api/device/reconnect": ("system", "触发设备重连"),
    "GET /config": ("system", "查看系统配置"),
    "POST /config": ("system", "修改系统配置"),
    # ---- 展厅大屏 ----
    "GET /exhibition": ("exhibition", "查看展厅大屏总览"),
    "GET /exhibition/log": ("exhibition", "查看展厅巡检日志"),
    "GET /exhibition_log": ("exhibition", "查看展厅巡检日志"),
    "POST /api/exhibition/ack": ("exhibition", "确认大屏告警"),
    "POST /api/exhibition/eventlog": ("exhibition", "查询播控电脑事件日志"),
    "POST /api/exhibition/log_ai": ("exhibition", "用 AI 分析巡检日志"),
    "POST /api/upload": ("exhibition", "采集机上报巡检结果"),
    "GET /mac": ("exhibition", "查看 MAC 登记表"),
    "POST /mac": ("exhibition", "登记 MAC 地址"),
    # ---- 交换机 ----
    "GET /switch": ("switch", "查看交换机列表"),
    "GET /switch/<int:did>": ("switch", "查看交换机详情"),
    "POST /api/switch/<int:did>/cli": ("switch", "执行交换机命令行"),
    "GET /vlan": ("switch", "查看 VLAN 规划"),
    "GET /arp": ("switch", "查看 ARP 表"),
    "GET /topo": ("switch", "查看拓扑图"),
    "GET /netmap": ("switch", "查看全网拓扑图"),
    # ---- 服务器 ----
    "GET /server": ("server", "查看服务器列表"),
    "GET /domain/server": ("server", "查看服务器域"),
    "GET /bmc": ("server", "查看 BMC 管理"),
    "GET /bmc/<did>/": ("server", "免密访问 BMC 管理口"),
    "GET /device/<int:did>": ("system", "查看设备详情"),
    "GET /domain/<dom>": ("system", "查看设备域"),
    # ---- DNS ----
    "GET /dns": ("dns", "查看 DNS 记录"),
    "POST /dns/sync": ("dns", "同步 DNS 记录"),
    "POST /dns/query": ("dns", "DNS 查询"),
    "POST /dns/add": ("dns", "新增 DNS 记录"),
    "POST /dns/update": ("dns", "修改 DNS 记录"),
    "POST /dns/delete": ("dns", "删除 DNS 记录"),
    # ---- Nginx ----
    "GET /nginx": ("nginx", "查看 Nginx 配置"),
    "POST /nginx/save": ("nginx", "保存 Nginx 配置"),
    "POST /nginx/op": ("nginx", "执行 Nginx 操作"),
    # ---- VPN ----
    "GET /vpn": ("vpn", "查看 VPN 用户"),
    "POST /vpn/sync": ("vpn", "同步 VPN 用户"),
    "POST /vpn/add": ("vpn", "新增 VPN 用户"),
    "POST /vpn/modify": ("vpn", "修改 VPN 用户"),
    "POST /vpn/delete": ("vpn", "删除 VPN 用户"),
    # ---- 平台跳转 ----
    "GET /portal": ("portal", "查看平台跳转"),
    "POST /portal/login": ("portal", "免密登录目标平台"),
    "GET /portal/pwd/<pid>": ("portal", "复制平台密码"),
    "GET /portal/pve/<pid>/": ("portal", "打开 PVE 免密页面"),
    "GET /portal/pve/<pid>/<path:sub>": ("portal", "访问 PVE 代理页面"),
    # ---- 告警处置 ----
    "GET /alerts": ("alert", "查看告警中心"),
    "GET /alerts/mutes": ("alert", "查看告警静默列表"),
    "POST /alerts/ack": ("alert", "确认单条告警"),
    "POST /alerts/ack_batch": ("alert", "批量确认告警"),
    "POST /alerts/mute": ("alert", "静默告警"),
    "POST /alerts/unmute": ("alert", "取消告警静默"),
    "POST /alerts/confirm": ("alert", "钉钉卡片确认告警"),
    # ---- AI ----
    "GET /ai": ("ai", "打开 AI 助手"),
    "POST /api/ai/chat": ("ai", "与 AI 助手对话"),
    "POST /api/ai/exec": ("ai", "执行 AI 指令"),
    # ---- 审批与流程 ----
    "GET /oa": ("oa", "查看离职/审批流程"),
    "GET /oa/offboard": ("oa", "查看离职注销明细"),
    "GET /oa/setup": ("oa", "查看审批接入配置"),
    "GET /oa/task/<int:tid>": ("oa", "查看审批任务详情"),
    "POST /oa/dingtalk/callback": ("oa", "接收钉钉审批回调"),
    "POST /oa/retry/<int:tid>": ("oa", "重试审批动作"),
    "GET /oa/templates": ("oa", "查看审批模板映射"),
    "POST /oa/templates": ("oa", "保存审批模板映射"),
    "POST /oa/templates/delete/<int:mid>": ("oa", "删除审批模板映射"),
}

# 路径前缀兜底（精确规则没命中时用）：前缀 → (分类, 动作)
OP_PREFIX_CN = (
    ("/api/switch/", ("switch", "交换机操作")),
    ("/switch/", ("switch", "交换机操作")),
    ("/api/ai/", ("ai", "AI 助手操作")),
    ("/api/exhibition/", ("exhibition", "展厅大屏操作")),
    ("/api/device/", ("system", "设备操作")),
    ("/api/dns/", ("dns", "DNS 操作")),
    ("/nginx/", ("nginx", "Nginx 操作")),
    ("/vpn/", ("vpn", "VPN 操作")),
    ("/portal/", ("portal", "平台跳转操作")),
    ("/alerts/", ("alert", "告警处置")),
    ("/oa/", ("oa", "审批流程操作")),
    ("/mfa/", ("login", "多因子认证操作")),
    ("/users/", ("system", "账号管理操作")),
    ("/devices/", ("system", "设备管理操作")),
    ("/exhibition", ("exhibition", "展厅大屏操作")),
    ("/domain/switch", ("switch", "交换机操作")),
    ("/domain/server", ("server", "服务器操作")),
    ("/domain/exhibition", ("exhibition", "展厅大屏操作")),
)

# 不记录的操作（噪声大且无审计价值）
OP_SKIP_PATHS = ("/favicon", "/static/", "/img/", "/captcha.png", "/api/health",
                 "/css/", "/js/", "/apple-touch-icon", "/shots/")

# 敏感参数关键字：字段名里含这些词的，值一律记为 ***（不落明文）
# 用关键字匹配而非固定名单 —— 否则 confirm/pwd/passwd/api_key 之类同义字段会漏出去
OP_SENSITIVE_WORDS = ("password", "passwd", "pwd", "secret", "token", "mfacode",
                      "captcha", "passphrase", "credential", "private", "apikey",
                      "api_key", "access_key", "auth", "session", "cookie",
                      "confirm", "repeat", "verify_code", "smscode")


def op_classify(method: str, path: str) -> tuple:
    """把 (方法, 路径) 归类成 (中文分类, 中文动作)。"""
    key = "%s %s" % (method, path)
    if key in OP_ROUTE_CN:
        return OP_ROUTE_CN[key]
    # 动态路径按 Flask 的路由规则匹配（把 <int:uid> 之类的占位符对齐）
    try:
        for rule in app.url_map.iter_rules():
            if rule.rule == path and method in (rule.methods or ()):
                rk = "%s %s" % (method, rule.rule)
                if rk in OP_ROUTE_CN:
                    return OP_ROUTE_CN[rk]
    except Exception:
        pass
    for pref, val in OP_PREFIX_CN:
        if path.startswith(pref):
            return val
    return ("other", "访问页面" if method == "GET" else "提交操作")


_cfg_cache = {"ts": 0.0, "data": {}}


def connect(with_db=True):
    kw = dict(host=DB_CFG["host"], port=int(DB_CFG.get("port", 3306)),
              user=DB_CFG["user"], password=DB_CFG["password"],
              charset=DB_CFG.get("charset", "utf8mb4"), autocommit=True,
              cursorclass=pymysql.cursors.DictCursor, connect_timeout=6)
    if with_db:
        kw["database"] = DB_CFG["database"]
    return pymysql.connect(**kw)


def q(sql, args=None, one=False):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, args or ())
            rows = cur.fetchall()
        return (rows[0] if rows else None) if one else rows
    finally:
        conn.close()


def ex(sql, args=None):
    conn = connect()
    try:
        with conn.cursor() as cur:
            return cur.execute(sql, args or ())
    finally:
        conn.close()


def conf(reload=False):
    """读取 app_config（30 秒缓存）。"""
    if reload or not _cfg_cache["data"] or time.time() - _cfg_cache["ts"] > 30:
        try:
            rows = q("SELECT k, v FROM app_config")
            _cfg_cache["data"] = {r["k"]: r["v"] for r in rows}
            _cfg_cache["ts"] = time.time()
        except Exception:
            pass
    return _cfg_cache["data"]


def cnum(key, default=0.0):
    try:
        return float(conf().get(key, default))
    except Exception:
        return float(default)


def retention_days():
    return max(1, int(cnum("retention_days", 7)))


# --------------------------------------------------------------------------
# Redis 缓存（应用 ↔ MySQL 之间的读加速层，2GB，allkeys-lru）
# conf/config.json → "redis"；Redis 不可用时所有页面自动退回直查 DB（永不阻塞）
# --------------------------------------------------------------------------
_REDIS = {"client": None, "checked": 0.0}


def cache_client():
    now = time.time()
    if _REDIS["client"] is None and now - _REDIS["checked"] > 60:
        _REDIS["checked"] = now
        try:
            import redis as _redis_mod
            rc = FILE_CFG.get("redis", {}) or {}
            if rc.get("enabled", True) and rc.get("host", "203.0.113.1"):
                _REDIS["client"] = _redis_mod.Redis(
                    host=rc.get("host", "203.0.113.1"),
                    port=int(rc.get("port", 6379)), db=int(rc.get("db", 0)),
                    password=rc.get("password") or None,
                    socket_timeout=1.5, socket_connect_timeout=1.5)
                _REDIS["client"].ping()
        except Exception:
            _REDIS["client"] = None
    return _REDIS["client"]


def cache_bump(*names):
    """写操作后递增版本号 → 相关缓存键立即失效。"""
    r = cache_client()
    if r is None:
        return
    try:
        p = r.pipeline()
        for n in names:
            p.incr("mon:ver:" + n)
        p.execute()
    except Exception:
        pass


def cached_rows(key, ttl, sql, args=None, versions=()):
    """q() 的 Redis 缓存版（只用于「结果可 JSON 往返」的查询：数值/字符串）。"""
    r = cache_client()
    k2 = "mon:cache:" + key
    if r is not None:
        try:
            if versions:
                vv = r.mget(["mon:ver:" + v for v in versions])
                k2 += ":" + hashlib.md5(
                    (str(vv) + sql + repr(args)).encode()).hexdigest()
            raw = r.get(k2)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
    rows = q(sql, args)
    if r is not None:
        try:
            r.setex(k2, int(ttl), json.dumps(rows, default=str, ensure_ascii=False))
        except Exception:
            pass
    return rows


# --------------------------------------------------------------------------
# 数据库结构自愈（首次启动或升级时自动补齐账号表 / 设备来源字段）
# --------------------------------------------------------------------------
# 初始账号：密码不在源码里。首次建号时从环境变量 MON_INIT_PWD_<用户名大写> 读取，
# 未设置则随机生成并打印到启动日志（仅打印一次）。
DEFAULT_USERS = [
    ("admin", "系统管理员", "admin"),
    ("viewer", "只读用户", "viewer"),
]


def ensure_schema():
    try:
        conn = connect()
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS exhibition_eventlog (
                id          BIGINT AUTO_INCREMENT PRIMARY KEY,
                host        VARCHAR(64)  NOT NULL COMMENT '播控电脑 IP',
                log_name    VARCHAR(32)  NOT NULL DEFAULT '' COMMENT 'System/Application',
                etime       DATETIME     NOT NULL COMMENT '事件时间',
                provider    VARCHAR(120) NOT NULL DEFAULT '' COMMENT '来源',
                event_id    INT          NOT NULL DEFAULT 0,
                message     TEXT,
                digest      CHAR(12)     NOT NULL DEFAULT '' COMMENT '去重指纹',
                category    VARCHAR(16)  NOT NULL DEFAULT '' COMMENT 'hardware/chrome/other',
                reported_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uk_ev (host, digest),
                KEY idx_time (etime),
                KEY idx_cat (category, etime)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
              COMMENT='展厅播控电脑 Windows 事件日志（错误级，采集机上报）'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS device_offline_streak (
                  device_id        INT NOT NULL PRIMARY KEY COMMENT 'device.id',
                  streak           INT      NOT NULL DEFAULT 0 COMMENT '连续几个周期不在线',
                  first_offline_at DATETIME NULL,
                  last_offline_at  DATETIME NULL,
                  updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                                            ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                COMMENT='离线连续周期计数（交换机/服务器 2 个周期、空调 3 个才告警）'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS mon_user (
                id            INT AUTO_INCREMENT PRIMARY KEY,
                username      VARCHAR(60)  NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                display_name  VARCHAR(120) NOT NULL DEFAULT '',
                role          VARCHAR(16)  NOT NULL DEFAULT 'viewer' COMMENT 'admin/viewer',
                enabled       TINYINT(1)   NOT NULL DEFAULT 1,
                created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_login    DATETIME     NULL,
                UNIQUE KEY uk_username (username)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='平台账号'""")
            # 钉钉 userId（审批节点办理人标识）：OA 节点任务里只有 userId、没有姓名，
            # 通讯录接口对这些 userId 返回 404 → 无法反查姓名，
            # 所以由管理员在此登记「平台账号 ↔ 钉钉 userId」的对应关系，
            # OA 模板映射里就能直接写审批人姓名（如 Peter）。
            for _col, _ddl in (
                ("dingtalk_userid", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '钉钉userId(审批节点办理人)'"),
            ):
                cur.execute("SHOW COLUMNS FROM mon_user LIKE %s", (_col,))
                if not cur.fetchone():
                    cur.execute("ALTER TABLE mon_user ADD COLUMN `%s` %s" % (_col, _ddl))
            for _col, _ddl in (
                ("location", "VARCHAR(60) NOT NULL DEFAULT '' COMMENT '物理位置(机柜/区域)'"),
                ("model_hint", "VARCHAR(60) NOT NULL DEFAULT '' COMMENT '型号(资产表)'"),
                ("port_desc", "VARCHAR(120) NOT NULL DEFAULT '' COMMENT '端口规格(资产表)'"),
                ("login_method", "VARCHAR(20) NOT NULL DEFAULT '' COMMENT 'ssh/telnet'"),
                ("watch_json", "JSON NULL COMMENT '巡检监控内容（采集机随上报推送）'"),
            ):
                cur.execute("SHOW COLUMNS FROM device LIKE %s", (_col,))
                if not cur.fetchone():
                    cur.execute("ALTER TABLE device ADD COLUMN `%s` %s" % (_col, _ddl))
            cur.execute("""CREATE TABLE IF NOT EXISTS topo_node (
                             ip VARCHAR(64) NOT NULL COMMENT '管理IP',
                             device_id INT NULL DEFAULT NULL,
                             name VARCHAR(200) NOT NULL DEFAULT '',
                             code VARCHAR(120) NOT NULL DEFAULT '',
                             role VARCHAR(120) NOT NULL DEFAULT '',
                             location VARCHAR(200) NOT NULL DEFAULT '',
                             model VARCHAR(60) NOT NULL DEFAULT '',
                             ports VARCHAR(120) NOT NULL DEFAULT '',
                             enabled TINYINT(1) NOT NULL DEFAULT 1,
                             fdb INT NOT NULL DEFAULT 0 COMMENT 'MAC表项数',
                             access INT NOT NULL DEFAULT 0 COMMENT '末端口下挂终端数',
                             scanned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             struct_changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                               COMMENT '结构(名称/位置/角色…)变化时间',
                             PRIMARY KEY (ip), KEY idx_loc (location)
                           ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                           COMMENT='3D拓扑节点预存（页面秒开用）'""")
            cur.execute("SHOW COLUMNS FROM topo_node LIKE 'struct_changed_at'")
            if not cur.fetchone():
                cur.execute("""ALTER TABLE topo_node
                               ADD COLUMN struct_changed_at DATETIME NOT NULL
                               DEFAULT CURRENT_TIMESTAMP
                               COMMENT '结构(名称/位置/角色…)变化时间'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS switch_port (
                             host VARCHAR(64) NOT NULL COMMENT '交换机管理IP',
                             idx INT NOT NULL COMMENT 'ifIndex',
                             name VARCHAR(80) NOT NULL DEFAULT '',
                             descr VARCHAR(120) NOT NULL DEFAULT '',
                             alias VARCHAR(120) NOT NULL DEFAULT '',
                             speed INT NOT NULL DEFAULT 0 COMMENT 'Mbps',
                             admin TINYINT NOT NULL DEFAULT 2 COMMENT '1=up 2=down',
                             oper TINYINT NOT NULL DEFAULT 2 COMMENT '1=up 2=down',
                             scanned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             struct_changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             PRIMARY KEY (host, idx)
                           ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                           COMMENT='3D端口面板预存（页面秒开用）'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS topo_link (
                             a VARCHAR(64) NOT NULL, b VARCHAR(64) NOT NULL,
                             a_port VARCHAR(64) NOT NULL DEFAULT '',
                             b_port VARCHAR(64) NOT NULL DEFAULT '',
                             scanned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             PRIMARY KEY (a, b)
                           ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                           COMMENT='3D拓扑链路预存（LLDP 实测）'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS mac_registry (
                             mac CHAR(12) NOT NULL COMMENT '归一化 MAC（12位小写hex）',
                             mac_fmt VARCHAR(20) NOT NULL DEFAULT '',
                             name VARCHAR(60) NOT NULL DEFAULT '',
                             names VARCHAR(255) NOT NULL DEFAULT '',
                             dept VARCHAR(60) NOT NULL DEFAULT '',
                             post VARCHAR(120) NOT NULL DEFAULT '',
                             dev_type VARCHAR(60) NOT NULL DEFAULT '',
                             region VARCHAR(20) NOT NULL DEFAULT '',
                             vlan VARCHAR(20) NOT NULL DEFAULT '',
                             note VARCHAR(255) NOT NULL DEFAULT '',
                             source VARCHAR(255) NOT NULL DEFAULT '',
                             conflict TINYINT(1) NOT NULL DEFAULT 0,
                             updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                               ON UPDATE CURRENT_TIMESTAMP,
                             PRIMARY KEY (mac), KEY idx_name (name)
                           ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='MAC登记表(人名映射)'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS mac_op_log (
                             id BIGINT AUTO_INCREMENT PRIMARY KEY,
                             op VARCHAR(10) NOT NULL COMMENT 'add/edit/del',
                             mac CHAR(12) NOT NULL,
                             mac_fmt VARCHAR(20) NOT NULL DEFAULT '',
                             name VARCHAR(60) NOT NULL DEFAULT '',
                             summary VARCHAR(500) NOT NULL DEFAULT '' COMMENT '变更摘要',
                             pushed TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否已实时推送钉钉',
                             by_user VARCHAR(60) NOT NULL DEFAULT '',
                             created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                             KEY idx_day (created_at)
                           ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                           COMMENT='MAC 登记操作日志（每天 9 点日报用）'""")
            cur.execute("SHOW COLUMNS FROM alert_event LIKE 'pushed_at'")
            if not cur.fetchone():
                cur.execute("""ALTER TABLE alert_event
                                 ADD COLUMN pushed_at DATETIME NULL COMMENT '机器人推送时间',
                                 ADD COLUMN push_ok TINYINT(1) NOT NULL DEFAULT 1,
                                 ADD COLUMN resolved_pushed_at DATETIME NULL,
                                 ADD COLUMN acked_by VARCHAR(60) NOT NULL DEFAULT '',
                                 ADD COLUMN acked_at DATETIME NULL""")
            for _col, _ddl in (
                ("dingtalk_unionid", "VARCHAR(64) NOT NULL DEFAULT '' COMMENT '钉钉 unionId'"),
                ("dingtalk_openid", "VARCHAR(64) NOT NULL DEFAULT ''"),
                ("dingtalk_nick", "VARCHAR(60) NOT NULL DEFAULT '' COMMENT '钉钉昵称'"),
                ("dingtalk_bound_at", "DATETIME NULL"),
            ):
                cur.execute("SHOW COLUMNS FROM mon_user LIKE %s", (_col,))
                if not cur.fetchone():
                    cur.execute("ALTER TABLE mon_user ADD COLUMN `%s` %s" % (_col, _ddl))
            cur.execute("SHOW COLUMNS FROM device LIKE 'name_locked'")
            if not cur.fetchone():
                cur.execute("""ALTER TABLE device ADD COLUMN name_locked TINYINT(1) NOT NULL DEFAULT 0
                               COMMENT '网页改过名=1，采集器不再覆盖 name'""")
            cur.execute("SHOW COLUMNS FROM device LIKE 'source'")
            if not cur.fetchone():
                cur.execute("""ALTER TABLE device ADD COLUMN source VARCHAR(16) NOT NULL DEFAULT 'auto'
                               COMMENT 'auto=采集器维护 manual=网页手工维护'""")
            cur.execute("SHOW COLUMNS FROM mon_user LIKE 'perms'")
            if not cur.fetchone():
                cur.execute("""ALTER TABLE mon_user ADD COLUMN perms VARCHAR(255) NOT NULL DEFAULT ''
                               COMMENT '允许修改的页面域,逗号分隔(admin 不受限)'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS dns_audit (
                id        INT AUTO_INCREMENT PRIMARY KEY,
                ts        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                username  VARCHAR(60)  NOT NULL DEFAULT '',
                zone      VARCHAR(120) NOT NULL DEFAULT '',
                action    VARCHAR(16)  NOT NULL DEFAULT '',
                name      VARCHAR(190) NOT NULL DEFAULT '',
                rtype     VARCHAR(10)  NOT NULL DEFAULT '',
                old_value VARCHAR(255) NOT NULL DEFAULT '',
                new_value VARCHAR(255) NOT NULL DEFAULT '',
                ok        TINYINT(1)   NOT NULL DEFAULT 1,
                message   VARCHAR(500) NOT NULL DEFAULT ''
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='DNS 变更审计'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS ops_audit (
                id        INT AUTO_INCREMENT PRIMARY KEY,
                ts        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                username  VARCHAR(60)  NOT NULL DEFAULT '',
                kind      VARCHAR(32)  NOT NULL DEFAULT '',
                target    VARCHAR(190) NOT NULL DEFAULT '',
                detail    MEDIUMTEXT,
                ok        TINYINT(1)   NOT NULL DEFAULT 1,
                KEY idx_ts (ts)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='高危操作审计(命令行/AI/Nginx)'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS device_ack (
                device_id  INT PRIMARY KEY,
                kinds      VARCHAR(255) NOT NULL DEFAULT '',
                ack_until  DATETIME     NULL,
                by_user    VARCHAR(60)  NOT NULL DEFAULT '',
                raw_status VARCHAR(16)  NOT NULL DEFAULT '',
                raw_text   VARCHAR(255) NOT NULL DEFAULT '',
                ts         DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='钉钉人工确认无异常'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS alert_mute (
                id          INT AUTO_INCREMENT PRIMARY KEY,
                domain      VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '告警域',
                device_id   INT          NULL     COMMENT 'device.id',
                dev_name    VARCHAR(120) NOT NULL DEFAULT '' COMMENT '冗余设备名，便于列表展示',
                kind        VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '告警类别',
                mute_key    VARCHAR(190) NOT NULL COMMENT 'k|域|设备id|类别 或 d|域|设备id',
                scope       VARCHAR(16)  NOT NULL DEFAULT 'dev_kind'
                            COMMENT 'dev_kind=设备+类别 / dev=整台设备',
                reason      VARCHAR(255) NOT NULL DEFAULT '',
                by_user     VARCHAR(60)  NOT NULL DEFAULT '',
                created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expire_at   DATETIME     NULL COMMENT 'NULL=长期屏蔽，直到手工取消',
                canceled_at DATETIME     NULL,
                canceled_by VARCHAR(60)  NOT NULL DEFAULT '',
                KEY idx_key    (mute_key),
                KEY idx_active (canceled_at, expire_at),
                KEY idx_domain (domain, canceled_at)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
              COMMENT='告警中心手工屏蔽：屏蔽期内相关告警不推送机器人（可取消）'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS vpn_user (
                username      VARCHAR(64)  NOT NULL PRIMARY KEY,
                description   VARCHAR(190) NOT NULL DEFAULT '' COMMENT '防火墙描述列（人名）',
                user_group    VARCHAR(64)  NOT NULL DEFAULT '',
                services      VARCHAR(120) NOT NULL DEFAULT '',
                user_role     VARCHAR(64)  NOT NULL DEFAULT '',
                access_limit  INT          NOT NULL DEFAULT 0,
                state         VARCHAR(16)  NOT NULL DEFAULT 'Active',
                fw_host       VARCHAR(64)  NOT NULL DEFAULT '',
                synced_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                              ON UPDATE CURRENT_TIMESTAMP,
                KEY idx_desc (description)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
              COMMENT='H3C 防火墙 SSL VPN 用户快照'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS vpn_op_log (
                id          INT AUTO_INCREMENT PRIMARY KEY,
                ts          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                username    VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '防火墙用户名',
                op          VARCHAR(16)  NOT NULL DEFAULT '' COMMENT 'add/mod/del/sync',
                by_user     VARCHAR(60)  NOT NULL DEFAULT '',
                ok          TINYINT(1)   NOT NULL DEFAULT 1,
                detail      MEDIUMTEXT,
                KEY idx_ts (ts),
                KEY idx_user (username)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
              COMMENT='VPN 用户增删改操作日志'""")
            # 用户操作日志（全站行为审计，保留 6 个月；仅 admin 可查）
            cur.execute("""CREATE TABLE IF NOT EXISTS user_op_log (
                id          BIGINT AUTO_INCREMENT PRIMARY KEY,
                ts          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
                username    VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '操作账号',
                display_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '显示名',
                role        VARCHAR(16)  NOT NULL DEFAULT '' COMMENT 'admin/viewer',
                ip          VARCHAR(64)  NOT NULL DEFAULT '',
                method      VARCHAR(8)   NOT NULL DEFAULT 'GET',
                path        VARCHAR(190) NOT NULL DEFAULT '' COMMENT '请求路径',
                category    VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '中文分类',
                action      VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '中文动作',
                summary     VARCHAR(500) NOT NULL DEFAULT '' COMMENT '中文摘要',
                detail      MEDIUMTEXT,
                ok          TINYINT(1)   NOT NULL DEFAULT 1,
                status_code INT          NOT NULL DEFAULT 0,
                elapsed_ms  INT          NOT NULL DEFAULT 0,
                KEY idx_ts (ts),
                KEY idx_user (username),
                KEY idx_cat (category)
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
              COMMENT='用户操作日志(全站行为,中文分类,保留6个月)'""")
            for uname, disp, role in DEFAULT_USERS:
                cur.execute("SELECT id FROM mon_user WHERE username=%s", (uname,))
                if not cur.fetchone():
                    pw = os.environ.get("MON_INIT_PWD_" + uname.upper()) \
                        or secrets.token_urlsafe(12)
                    cur.execute("""INSERT INTO mon_user (username, password_hash, display_name, role)
                                   VALUES (%s,%s,%s,%s)""",
                                (uname, generate_password_hash(pw), disp, role))
                    print("[ensure_schema] init user '%s' initial password: %s "
                          "(set env MON_INIT_PWD_%s to control it)"
                          % (uname, pw, uname.upper()), flush=True)
        conn.close()
    except Exception as e:                                    # pragma: no cover
        print("[ensure_schema] %s" % e)


# --------------------------------------------------------------------------
# 鉴权
# --------------------------------------------------------------------------
RECON_JS = """
<script>
(function () {
  document.addEventListener('click', function (ev) {
    var t = ev.target || {};
    var b = t.closest ? t.closest('.btn-recon') : null;
    if (!b || b.disabled) { return; }
    var old = b.innerHTML;
    b.disabled = true;
    b.innerHTML = '⏳ 重连中…';
    fetch('/api/device/reconnect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: parseInt(b.getAttribute('data-id'), 10) })
    }).then(function (r) { return r.json(); }).then(function (j) {
      if (!j.ok) { b.innerHTML = old; b.disabled = false; alert(j.message || '重连失败'); return; }
      b.innerHTML = j.reachable ? '✅ 已连上' : '❌ 仍不通';
      b.title = j.message || '';
      // 各域表格列数不同（交换机多一列位置），别去改单元格，直接刷新拿最新状态
      setTimeout(function () { location.reload(); }, j.reachable ? 1200 : 2600);
    }).catch(function (e) {
      b.innerHTML = old; b.disabled = false; alert('重连请求失败：' + e);
    });
  });
})();
</script>"""

PUBLIC_PATHS = ("/login", "/favicon-512.png", "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png",
                "/favicon-192.png", "/captcha.png",
                "/login/dingtalk", "/login/dingtalk/callback",
                # 钉钉 OA 审批事件回调：钉钉服务器不会带平台会话，只能靠请求本身鉴权。
                # 安全依据：加密模式下强制 AES 解密 + SHA1 验签（mon_oa.decrypt_event）；
                # 明文模式下强制校验事件签名且未配置 token 时一律拒绝执行（fail-closed），
                # 避免任何人伪造审批事件触发 MAC 登记 / 交换机配置变更。
                "/oa/dingtalk/callback",
                # 钉钉群机器人卡片「✅ 确认」按钮的落地点：钉钉客户端里没有平台
                # 会话，只能靠 URL 里的 HMAC 签名 + 有效期校验（mon_alert.verify_confirm），
                # 且该入口只能把某条告警置为已确认。
                "/alerts/confirm")
PUBLIC_PREFIXES = ()                      # /api/ 与 /img/ 在 _guard 里单独严格校验

# ---------- 模块级兜底守卫（防侵入）----------
# 路径前缀 -> "admin"（仅管理员）或 ("read"|"write", 模块)
# 作用：即使某个页面/接口将来忘了加装饰器，这里也会按模块权限拦下越权访问。
# 只做「收紧」，不会放宽任何既有校验。
GUARD_RULES = (
    ("/domain/exhibition", ("read", "exhibition")),
    ("/domain/switch", ("read", "switch")),
    ("/domain/server", ("read", "server")),
    ("/switch/", ("read", "switch")),
    ("/arp", ("read", "switch")),
    ("/topo", ("read", "switch")),
    ("/vlan", ("read", "switch")),
    ("/mac", ("read", "switch")),
    ("/shots", ("read", "exhibition")),
    ("/dns", ("read", "dns")),
    ("/nginx", ("read", "nginx")),
    ("/vpn", ("read", "vpn")),
    ("/portal", ("read", "portal")),
    ("/devices", "admin"),
    ("/config", "admin"),
    ("/users", "admin"),
    # 用户操作日志：仅管理员可查（双保险：路由 @admin_required + 此处兜底）
    ("/user-log", "admin"),
)
# /img/ 下允许公开访问的静态图（各自另有令牌校验，如日报饼图）
IMG_WHITELIST = ("/img/ai-robot.png", "/img/daily-pie.png")
_login_fail = {}          # ip -> [失败次数, 首次失败时间]

# ---------------- 登录验证码 ----------------
# 答案由 HMAC(secret_key, sid) 派生（见 mon_chart.captcha_code），服务端只记
# sid 是否已用过；这样答案不会落到客户端可读的地方，而 sid 每次刷新都随机。
CAPTCHA_TTL = 600         # 验证码有效期（秒）
_captcha_used = {}        # sid -> 首次使用时间
_SID_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")


def _new_sid() -> str:
    return secrets.token_hex(8)


def _sanitize_sid(raw) -> str:
    s = re.sub(r"[^0-9a-fA-F]", "", str(raw or ""))[:64]
    return s if len(s) >= 8 else ""


def _captcha_answer(sid: str) -> str:
    return mon_chart.captcha_code(SECRET_KEY, sid)


def _prune_captcha(now: float | None = None) -> None:
    now = now or time.time()
    for k in [k for k, t in _captcha_used.items() if now - t > CAPTCHA_TTL]:
        _captcha_used.pop(k, None)


def captcha_check(sid, code) -> tuple:
    """校验验证码，返回 (是否通过, 错误提示)。一次性使用 + 10 分钟过期。"""
    now = time.time()
    _prune_captcha(now)
    s = _sanitize_sid(sid)
    c = str(code or "").strip().upper()
    if not s or not _SID_RE.match(s):
        return False, "验证码已失效，请点「换一张」后重试"
    if s in _captcha_used:
        return False, "验证码已使用过，请点「换一张」后重试"
    if not c or c != _captcha_answer(s):
        _captcha_used[s] = now          # 输错也作废，强制换一张
        return False, "验证码错误，请重新输入"
    _captcha_used[s] = now              # 用过即失效，防重放
    return True, ""


def captcha_used_count() -> int:
    return len(_captcha_used)


def current_user():
    return getattr(g, "user", None)


def is_admin():
    u = current_user()
    return bool(u and u.get("role") == "admin")


def parse_perms(raw) -> dict:
    """解析 perms 字段 -> {模块: "r"|"w"}。

    存储格式：`exhibition:w,switch:r`（无 `:级别` 后缀的旧数据按「可修改」处理）。
    """
    out = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            k, v = item.split(":", 1)
        else:
            k, v = item, "w"          # 兼容旧格式：逗号列举 = 可修改
        k, v = k.strip(), v.strip().lower()
        if k in PERM_KEYS and v in ("r", "w"):
            out[k] = v
    return out


def fmt_perms(m) -> str:
    """{模块: 级别} -> 存储字符串（固定顺序）。"""
    return ",".join("%s:%s" % (k, m[k]) for k in PERM_KEYS if m.get(k) in ("r", "w"))


def user_perm_map() -> dict:
    """当前用户 {模块: "r"|"w"}（admin = 全部可修改）。"""
    u = current_user()
    if not u:
        return {}
    if u.get("role") == "admin":
        return {k: "w" for k in PERM_KEYS}
    return parse_perms(u.get("perms"))


def user_perms() -> set:
    """当前用户可访问（只读或可修改）的模块集合。"""
    return set(user_perm_map())


def can_read(dom) -> bool:
    """有查看权限（只读或可修改）。"""
    return dom in user_perm_map()


def can_write(dom) -> bool:
    """有修改权限。"""
    return user_perm_map().get(dom) == "w"


def perm_level(dom) -> str:
    return user_perm_map().get(dom, "")


def perm_required(dom):
    """写接口按域校验修改权限（admin 天然通过）。"""
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            if not can_write(dom):
                abort(403)
            return fn(*a, **kw)
        return inner
    return deco


def read_required(dom):
    """读接口按域校验查看权限。"""
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            if not can_read(dom):
                abort(403)
            return fn(*a, **kw)
        return inner
    return deco


def perm_cn(perms) -> str:
    """人类可读的权限描述；接受存储字符串或 {模块: 级别}。"""
    m = perms if isinstance(perms, dict) else parse_perms(perms)
    w = [PERM_CN[k] for k in PERM_KEYS if m.get(k) == "w"]
    r = [PERM_CN[k] for k in PERM_KEYS if m.get(k) == "r"]
    parts = []
    if w:
        parts.append("可修改 " + "、".join(w))
    if r:
        parts.append("只读 " + "、".join(r))
    return "；".join(parts)


def login_required(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if current_user() is None:
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return inner


def admin_required(fn):
    """写操作/管理页专用：非管理员一律拒绝。"""
    @wraps(fn)
    def inner(*a, **kw):
        if not is_admin():
            if request.method == "POST":
                abort(403)
            flash("该功能仅管理员可用")
            return redirect(url_for("home"))
        return fn(*a, **kw)
    return inner


# --------------------------------------------------------------------------
# 小工具：内联 SVG 折线图（不依赖任何前端 CDN，内网也能画）
# --------------------------------------------------------------------------
def sparkline(values, width=120, height=28, color="#39c6ff"):
    vals = [float(v) for v in values if v is not None]
    if len(vals) < 2:
        return f'<svg width="{width}" height="{height}"></svg>'
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    step = width / float(len(vals) - 1)
    pts = " ".join(f"{i*step:.1f},{height - (v-lo)/rng*(height-4) - 2:.1f}"
                   for i, v in enumerate(vals))
    return (f'<svg width="{width}" height="{height}" class="spark">'
            f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="1.6"/></svg>')


# 图表时间范围预设（URL 参数 ?range=）
CHART_RANGES = [
    ("1h", "近 1 小时", 3600),
    ("6h", "近 6 小时", 6 * 3600),
    ("24h", "近 24 小时", 24 * 3600),
    ("3d", "近 3 天", 3 * 86400),
    ("7d", "近 7 天", 7 * 86400),
]


def _parse_dt_local(s):
    """解析 datetime-local 形式的时间字符串。

    浏览器 <input type="datetime-local"> 提交 "YYYY-MM-DDTHH:MM"，
    但 URL 里 "T" 常被编码成空格（%20），两种都要认。
    """
    s = (s or "").strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_chart_range(days):
    """解析图表时间范围 → (标签, 起, 止)。

    - ?range=1h|6h|24h|3d|7d  → 相对时间窗
    - ?from=YYYY-MM-DDTHH:MM&to=YYYY-MM-DDTHH:MM → 自定义区间
    - 都不给 → 默认保留期内全部（近 {days} 天）

    返回 (label, t_from, t_to)；t_from/t_to 为 None 表示「不设限」。
    """
    now = datetime.now()
    # 自定义区间
    fs = (request.args.get("from") or "").strip()
    tsv = (request.args.get("to") or "").strip()
    if fs and tsv:
        f = _parse_dt_local(fs)
        t = _parse_dt_local(tsv)
        if f and t and f < t:
            # 最多回溯到保留期起点，更早的数据已被清理
            floor = now - timedelta(days=days)
            if f < floor:
                f = floor
            if t > now:
                t = now
            label = "%s ~ %s" % (f.strftime("%m-%d %H:%M"), t.strftime("%m-%d %H:%M"))
            return label, f, t
    # 预设
    rk = (request.args.get("range") or "").strip()
    for key, label, sec in CHART_RANGES:
        if rk == key:
            if sec >= days * 86400:
                floor = now - timedelta(days=days)
                return "近 %d 天" % days, floor, now
            return label, now - timedelta(seconds=sec), now
    # 默认：保留期内全部
    return "近 %d 天" % days, None, None


def _chart_range_bar(rng_label, days, did):
    """时间范围选择条（预设快捷键 + 自定义起止时间表单）。"""
    cur = (request.args.get("range") or "").strip()
    chips = []
    for key, label, sec in CHART_RANGES:
        on = " on" if cur == key else ""
        chips.append(f"<a class='chip{on}' href='/device/{did}?range={key}'>{label}</a>")
    now = datetime.now()
    fs = (request.args.get("from") or "").strip()
    tsv = (request.args.get("to") or "").strip()
    if not fs:
        fs = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M")
    if not tsv:
        tsv = now.strftime("%Y-%m-%dT%H:%M")
    return ("<div class='rangebar'><span class='muted'>时间范围</span>"
            + "".join(chips)
            + "<span class='muted'>·</span>"
            + f"<form class='rangefrm' method='get' action='/device/{did}'>"
            + f"<input type='datetime-local' name='from' value='{fs}'>"
            + "<span class='muted'>→</span>"
            + f"<input type='datetime-local' name='to' value='{tsv}'>"
            + "<button type='submit' class='btn-sm'>查询</button></form>"
            + f"<span class='muted' style='margin-left:auto'>当前：{rng_label}</span>"
            + "</div>")


def _alive_rate(did, days=7):
    """设备存活率（%）：基于平台自身 metric_history 的 alive 采样。

    不用 Prometheus 的 avg_over_time —— 实测其 7 天窗口存在整段缺失
    （11-11~11-15 完全无样本），直接求平均会把采样缺口算成存活。
    metric_history 由采集器每轮写入，实测连续无缺口。
    """
    row = q("""SELECT COUNT(*) n, AVG(value) avg_v,
                      MIN(ts) first_ts, MAX(ts) last_ts
               FROM metric_history WHERE device_id=%s AND metric='alive'
               AND ts >= NOW() - INTERVAL %s DAY""", (did, days), one=True)
    if not row or not row["n"]:
        return None
    return {
        "rate": round(float(row["avg_v"] or 0) * 100, 3),
        "samples": int(row["n"]),
        "down": int(round((1 - float(row["avg_v"] or 0)) * int(row["n"]))),
        "first_ts": row["first_ts"],
        "last_ts": row["last_ts"],
    }


def _fmt_ts(dt, span_sec):
    """按时间跨度选合适的刻度标签格式。"""
    if span_sec < 6 * 3600:
        return dt.strftime("%H:%M")
    if span_sec < 3 * 86400:
        return dt.strftime("%m-%d %H:%M")
    return dt.strftime("%m-%d")


def _downsample(points, max_pts=1200):
    """点数过多时按「每桶取首尾 + 极值」降采样，保留尖峰不被抹平。

    points: [(ts, value)]，已按 ts 升序。返回同构列表。
    每桶最多产出 4 个点（首/最小/最大/尾），所以桶数 = max_pts/4，
    保证最终点数不超过 max_pts。
    """
    n = len(points)
    if n <= max_pts:
        return points
    nbuckets = max(1, max_pts // 4)
    bucket = (n + nbuckets - 1) // nbuckets
    out = []
    for i in range(0, n, bucket):
        chunk = points[i:i + bucket]
        if not chunk:
            continue
        out.append(chunk[0])
        if len(chunk) > 2:
            # 保留桶内极值，尖峰（温度骤升、CPU 打满）不会被降采样吃掉
            out.append(min(chunk, key=lambda p: p[1]))
            out.append(max(chunk, key=lambda p: p[1]))
        if len(chunk) > 1:
            out.append(chunk[-1])
    # 去重（相邻可能重复）并保持时间升序
    seen = set()
    res = []
    for ts, v in sorted(out, key=lambda p: p[0]):
        if ts in seen:
            continue
        seen.add(ts)
        res.append((ts, v))
    return res


def line_chart(series, width=760, height=220, unit="", title="", ts=None, y_range=None):
    """series: [(标签, [值...], 颜色)]；ts: 与各序列等长的时间戳列表（可选）。

    传入 ts 时：
      * 画底部时间轴（按跨度自动选标签格式）
      * 输出 data-* 属性供前端做悬停读数（显示该时间点的具体数值）
      * 点数过多时降采样，避免单张图几万个点把浏览器拖垮

    y_range: (min, max) 固定 Y 轴范围。二值指标（如存活 0/1）用它把轴
    固定在 0~1，曲线贴顶=始终在线、掉到底=离线，一眼可读。
    """
    series = [(n, [float(v) for v in vs if v is not None], c) for n, vs, c in series]
    series = [s for s in series if s[1]]
    if not series:
        return '<div class="muted">暂无历史数据</div>'
    # 时间戳（各序列共用一条时间轴；缺失则用序号当 x）
    if ts:
        ts = list(ts)
        npts = min([len(s[1]) for s in series])
        ts = ts[:npts]
        series = [(nm, vs[:npts], c) for nm, vs, c in series]
        series = [s for s in series if s[1]]
        if not series:
            return '<div class="muted">暂无历史数据</div>'
    n = max(len(s[1]) for s in series)
    allv = [v for _, vs, _ in series for v in vs]
    lo, hi = min(allv), max(allv)
    if y_range:
        lo, hi = float(y_range[0]), float(y_range[1])
    elif hi == lo:
        hi = lo + 1
    pad_l, pad_b, pad_t, pad_r = 46, 26, 12, 12
    if ts:
        pad_b = 34          # 给时间轴留位置
    w = width - pad_l - pad_r
    h = height - pad_b - pad_t

    def _ypx(v):
        """数值 → 像素 y（悬停落点与曲线用同一套换算，保证落点精确落在曲线上）。"""
        return pad_t + h - (v - lo) / (hi - lo) * h

    parts = [f'<svg viewBox="0 0 {width} {height}" class="chart">']
    # Y 轴刻度标签格式：按**刻度自身的值**选精度，不能按值域一刀切。
    # 例：存活状态值域 0~1，5 条刻度是 1 / 0.75 / 0.5 / 0.25 / 0，
    #     用 "%d" 会全部显示成 "1 1 1 0 0"；必须保留小数才看得懂。
    def _tick_fmt(val):
        if abs(val - round(val)) < 1e-9:
            return "%d" % round(val)
        if abs(val * 10 - round(val * 10)) < 1e-9:
            return "%.1f" % val
        return "%.2f" % val

    for i in range(5):
        y = pad_t + h * i / 4.0
        val = hi - (hi - lo) * i / 4.0
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width-pad_r}" y2="{y:.1f}" '
                     f'stroke="#16345c" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l-6}" y="{y+4:.1f}" text-anchor="end" '
                     f'font-size="10" fill="#7d97b8">{_tick_fmt(val)}</text>')
    # ---- 时间轴 ----
    ybase = pad_t + h
    if ts:
        t0, t1 = ts[0], ts[-1]
        span = max(1, t1 - t0)
        # 取 5 段刻度（含首尾）
        ntick = 5
        ticks = [t0 + span * k / float(ntick) for k in range(ntick + 1)]
        for k, tv in enumerate(ticks):
            x = pad_l + (tv - t0) / float(span) * w
            parts.append(f'<line class="xtick" x1="{x:.1f}" y1="{ybase:.1f}" '
                         f'x2="{x:.1f}" y2="{ybase+4:.1f}" stroke="#16345c" stroke-width="1"/>')
            lab = _fmt_ts(datetime.fromtimestamp(tv), span)
            anchor = "start" if k == 0 else ("end" if k == ntick else "middle")
            parts.append(f'<text class="xlab" x="{x:.1f}" y="{ybase+16:.1f}" '
                         f'text-anchor="{anchor}" font-size="10" fill="#7d97b8">{lab}</text>')
        # 悬停辅助线（默认隐藏，前端控制）
        parts.append(f'<line class="cxline" x1="0" y1="{pad_t}" x2="0" y2="{ybase}" '
                     f'stroke="#41c7ff" stroke-width="1" stroke-dasharray="4 3" opacity="0"/>')
    for name, vs, color in series:
        step = w / float(max(1, n - 1))
        pts = " ".join(f"{pad_l + i*step:.1f},{_ypx(v):.1f}" for i, v in enumerate(vs))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2"/>')
    if ts:
        # 悬停落点圆（每个序列一个，data-si 与前端 series 下标一致）
        for si, (name, vs, color) in enumerate(series):
            parts.append(f'<circle class="cdot" data-si="{si}" '
                         f'cx="-99" cy="-99" r="3.5" fill="{color}" stroke="#eaf6ff" opacity="0"/>')
    parts.append(f'<text x="{pad_l}" y="{height-4}" font-size="10" fill="#7d97b8">'
                 f'{unit}</text>')
    lg = []
    for name, vs, color in series:
        lg.append(f'<span class="lg"><i style="background:{color}"></i>{name}</span>')
    parts.append("</svg>")
    head = ('<div class="chart-head">' + title + " " + "".join(lg) + "</div>")
    # 悬停读数所需数据放到 data-* 属性里（前端按 x 反查最近点）
    if ts:
        payload = {
            "ts": [int(t) for t in ts],
            # y 坐标在服务端算好，前端直接用 → 落点与曲线完全重合
            "series": [{"name": nm, "color": c,
                        "v": [round(v, 3) for v in vs],
                        "y": [round(_ypx(v), 1) for v in vs]}
                       for nm, vs, c in series],
            "pad_l": pad_l, "w": w, "n": n,
        }
        attrs = (" data-chart='%s'" % json.dumps(payload, ensure_ascii=False)
                 .replace("'", "&#39;"))
        return ('<div class="chartwrap"' + attrs + '>' + head + "".join(parts)
                + '<div class="ctip"></div></div>')
    return ('<div class="chartwrap">' + head + "".join(parts) + '</div>')


STATUS_COLORS = {"ok": "#2bf5b6", "warn": "#ffb648", "bad": "#ff5c68",
                 "offline": "#4f6d94", "unknown": "#35507a"}
PIE_ORDER = ("ok", "warn", "bad", "offline", "unknown")


def pie_chart(counts: dict, size=168, hole=0.60, dom: str = "") -> str:
    """环形饼图（纯内联 SVG，不依赖任何前端库）· 深色发光风。

    counts: {"ok": 19, "warn": 1, "bad": 0, "offline": 0, "unknown": 0}
    dom:    设备域（如 "exhibition"）。给了就在中心数字与图例数字上挂 data-dom，
            前端点一下弹出该域设备明细（走 /api/domain/devices）。
    """
    import math
    vals = {k: int(counts.get(k, 0) or 0) for k in PIE_ORDER}
    total = sum(vals.values())
    r = size / 2.0
    inner = r * hole
    cx = cy = r
    ring = (r + inner) / 2.0
    width = r - inner
    glow_w = width + 7
    parts = [f'<svg width="{size}" height="{size}" viewBox="0 0 {size} {size}" class="piesvg">']
    if total <= 0:
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{ring:.2f}" fill="none" '
                     f'stroke="#16345c" stroke-width="{width:.2f}"/>')
    else:
        # 只有一个非零类别时直接画整圆环，避免 arc 退化
        nz = [k for k in PIE_ORDER if vals[k] > 0]
        if len(nz) == 1:
            c = STATUS_COLORS[nz[0]]
            parts.append(f'<circle cx="{cx}" cy="{cy}" r="{ring:.2f}" fill="none" '
                         f'stroke="{c}" stroke-opacity=".22" stroke-width="{glow_w:.2f}"/>')
            parts.append(f'<circle cx="{cx}" cy="{cy}" r="{ring:.2f}" fill="none" '
                         f'stroke="{c}" stroke-width="{width:.2f}"/>')
        else:
            ang = -math.pi / 2
            for k in PIE_ORDER:
                v = vals[k]
                if v <= 0:
                    continue
                frac = v / float(total)
                a2 = ang + frac * 2 * math.pi
                large = 1 if frac > 0.5 else 0
                x1, y1 = cx + r * math.cos(ang), cy + r * math.sin(ang)
                x2, y2 = cx + r * math.cos(a2), cy + r * math.sin(a2)
                x3, y3 = cx + inner * math.cos(a2), cy + inner * math.sin(a2)
                x4, y4 = cx + inner * math.cos(ang), cy + inner * math.sin(ang)
                d = (f"M {x1:.2f} {y1:.2f} A {r:.2f} {r:.2f} 0 {large} 1 {x2:.2f} {y2:.2f} "
                     f"L {x3:.2f} {y3:.2f} A {inner:.2f} {inner:.2f} 0 {large} 0 "
                     f"{x4:.2f} {y4:.2f} Z")
                col = STATUS_COLORS[k]
                # 光晕层：粗一圈、低透明度的描边（同形状 stroke 近似）
                parts.append(f'<circle cx="{cx}" cy="{cy}" r="{ring:.2f}" fill="none" '
                             f'stroke="{col}" stroke-opacity=".16" stroke-width="{glow_w:.2f}"/>')
                parts.append(f'<path d="{d}" fill="{col}"/>')
                ang = a2
    # 中心数字（+「台设备」）：点了看该域全部设备的明细（dvOpen 见 DEVICE_MODAL_JS）
    _num = (f'<text x="{cx}" y="{cy - 1}" text-anchor="middle" font-size="27" '
            f'font-weight="600" fill="#eaf6ff">{total}</text>'
            f'<text x="{cx}" y="{cy + 17}" text-anchor="middle" font-size="11" '
            f'fill="#7d97b8">台设备</text>')
    if dom:
        parts.append('<g class="clic" data-dom="%s" data-st="">'
                     '<title>点击查看该类型的设备明细</title>%s</g>' % (dom, _num))
    else:
        parts.append(_num)
    parts.append("</svg>")
    def _pl(k):
        """一行图例；有 dom 时整行可点 → 只看该状态的设备（datasets 由 JS 绑定）。"""
        if dom:
            return ('<div class="pl clic" data-dom="%s" data-st="%s" title="点击查看%s设备">'
                    '<i style="background:%s;color:%s"></i><span>%s</span><b>%s</b></div>'
                    % (dom, k, STATUS_CN[k], STATUS_COLORS[k], STATUS_COLORS[k],
                       STATUS_CN[k], vals[k]))
        return ('<div class="pl"><i style="background:%s;color:%s"></i>'
                '<span>%s</span><b>%s</b></div>'
                % (STATUS_COLORS[k], STATUS_COLORS[k], STATUS_CN[k], vals[k]))

    legend = "".join(_pl(k) for k in PIE_ORDER if vals[k] > 0)
    if not legend:
        legend = "<div class='pl'><span>暂无设备</span></div>"
    return f"<div class='piewrap'>{''.join(parts)}<div class='pielegend'>{legend}</div></div>"


def _e(v):
    """HTML 转义（用于把用户录入的内容安全回显）。"""
    s = "" if v is None else str(v)
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&#39;"))


# --------------------------------------------------------------------------
# 页面模板
# --------------------------------------------------------------------------
CSS = r"""
/* ============ IT统一运维平台 · 深色科技风（参考 SPACE icloud 大屏） ============ */
*{box-sizing:border-box}
body{margin:0;color:#d7e6f7;
 background:radial-gradient(1200px 500px at 70% -10%,#0d3568 0%,transparent 60%),
            linear-gradient(160deg,#04122e 0%,#062045 55%,#04122e 100%);
 background-attachment:fixed;
 font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
a{color:#39c6ff;text-decoration:none}
.wrap{max-width:1240px;margin:0 auto;padding:0 18px 60px}
/* 顶栏 */
.top{position:sticky;top:0;z-index:50;background:rgba(4,16,38,.86);
 border-bottom:1px solid rgba(41,201,255,.25);
 backdrop-filter:blur(8px);padding:13px 0;margin-bottom:22px;box-shadow:0 4px 24px rgba(0,0,0,.35)}
.top .wrap{display:flex;align-items:center;gap:18px;padding-bottom:0}
.top h1{font-size:17px;margin:0;font-weight:600;white-space:nowrap;
 color:#eaf6ff;text-shadow:0 0 14px rgba(41,201,255,.55)}
.blogo{height:24px;width:24px;border-radius:6px;vertical-align:-6px;margin-right:9px;box-shadow:0 0 10px rgba(41,201,255,.5);background:rgba(4,16,38,.5)}
.top nav{display:flex;gap:4px;margin-left:auto;flex-wrap:wrap;align-items:center}
.top nav a{color:#9db8d9;padding:6px 11px;border-radius:6px;font-size:13px;border:1px solid transparent}
.top nav a:hover{background:rgba(41,201,255,.12);color:#eaf6ff;border-color:rgba(41,201,255,.3)}
.top nav a.on{background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;
 border-color:rgba(41,201,255,.6);box-shadow:0 0 12px rgba(18,183,255,.45)}
/* 二级菜单（交换机 / 系统管理） */
.top nav details{position:relative}
.top nav summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:5px;
 color:#9db8d9;padding:6px 11px;border-radius:6px;font-size:13px;border:1px solid transparent}
.top nav summary::-webkit-details-marker{display:none}
.top nav summary:hover{background:rgba(41,201,255,.12);color:#eaf6ff;
 border-color:rgba(41,201,255,.3)}
.top nav summary.on{background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;
 border-color:rgba(41,201,255,.6);box-shadow:0 0 12px rgba(18,183,255,.45)}
.caret{width:0;height:0;border-left:4px solid transparent;border-right:4px solid transparent;
 border-top:5px solid currentColor;opacity:.8;transition:transform .15s}
details[open] .caret{transform:rotate(180deg)}
.navmenu{position:absolute;top:calc(100% + 8px);left:0;min-width:178px;z-index:70;
 display:flex;flex-direction:column;gap:2px;padding:6px;
 background:linear-gradient(160deg,rgba(13,40,82,.985),rgba(7,24,52,.985));
 border:1px solid rgba(41,201,255,.28);border-radius:10px;
 box-shadow:0 14px 34px rgba(0,0,0,.55)}
.navmenu a{padding:7px 10px;border-radius:7px;font-size:12.5px;color:#a9c3e2;
 border:1px solid transparent;white-space:nowrap}
.navmenu a:hover{background:rgba(41,201,255,.14);color:#eaf6ff}
.navmenu a.on{background:rgba(18,183,255,.24);color:#fff;border-color:rgba(41,201,255,.45)}
.top nav .badge{margin-left:5px}
.who{display:flex;align-items:center;gap:8px;margin-left:10px;padding-left:12px;
 border-left:1px solid rgba(41,201,255,.25);color:#9db8d9;font-size:12px;white-space:nowrap}
.who b{color:#eaf6ff;font-weight:600}
.btn-out{background:rgba(41,201,255,.1);color:#9db8d9;border:1px solid rgba(41,201,255,.35);
 border-radius:6px;padding:4px 10px;font-size:12px}
.btn-out:hover{background:rgba(41,201,255,.22);color:#fff}
/* 卡片：半透明深蓝 + 青色发光描边 */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin-bottom:20px}
.card,.piecard,table,form.cfg,details.addbox,.shot,.empty,.tabs a{
 background:linear-gradient(160deg,rgba(13,40,82,.72),rgba(7,24,52,.72));
 border:1px solid rgba(41,201,255,.20);border-radius:12px}
.card{padding:16px;box-shadow:0 0 0 1px rgba(0,0,0,.15),0 8px 26px rgba(0,0,0,.30)}
.card .hd{display:flex;align-items:center;gap:8px;color:#8fb4dd;font-size:13px}
.card .big{font-size:27px;font-weight:600;margin:8px 0 2px;color:#eaf6ff;
 text-shadow:0 0 12px rgba(41,201,255,.35)}
.card .sub{color:#7d97b8;font-size:12px}
.card.bad{border-left:3px solid #ff5c68;box-shadow:0 0 16px rgba(255,92,104,.14)}
.card.warn{border-left:3px solid #ffb648;box-shadow:0 0 16px rgba(255,182,72,.12)}
h2{font-size:15px;margin:24px 0 10px;color:#cfe4fb}
/* 表格 */
table{width:100%;border-collapse:collapse;overflow:hidden;
 box-shadow:0 8px 26px rgba(0,0,0,.28)}
th,td{padding:9px 12px;text-align:left;border-bottom:1px solid rgba(41,201,255,.12);
 font-size:13px;vertical-align:middle;color:#c4d8ee}
th{background:rgba(9,30,62,.85);color:#8fb4dd;font-weight:600;font-size:12px}
tr:last-child td{border-bottom:none}
tr:hover td{background:rgba(41,201,255,.05)}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
.pill.ok{background:rgba(43,245,182,.12);color:#2bf5b6;border:1px solid rgba(43,245,182,.35)}
.pill.warn{background:rgba(255,182,72,.12);color:#ffb648;border:1px solid rgba(255,182,72,.4)}
.pill.bad{background:rgba(255,92,104,.13);color:#ff7b85;border:1px solid rgba(255,92,104,.45)}
.pill.off{background:rgba(120,146,180,.12);color:#8aa3c4;border:1px solid rgba(120,146,180,.35)}
.pill.unk{background:rgba(120,146,180,.10);color:#8aa3c4;border:1px solid rgba(120,146,180,.3)}
.muted{color:#7d97b8;font-size:12px}
/* ---- 设备管理页：表格排版 + 监控内容勾选 ---- */
.devtable{table-layout:auto;width:100%}
.devtable th,.devtable td{white-space:nowrap}
.devtable th.c-name,.devtable td.c-name{white-space:normal;min-width:150px}
.devtable th.c-watch,.devtable td.c-watch{white-space:normal;min-width:260px;max-width:340px}
.devtable td.c-name{font-weight:600}
.devtable .nm-long{border-bottom:1px dashed rgba(41,201,255,.45);cursor:pointer}
.devtable .nm-long.open{border-bottom:none;white-space:normal}
.devtable .wchips{display:flex;flex-wrap:wrap;gap:4px}
.devtable .wchips .tag{white-space:nowrap}
.devtable td.c-act{white-space:nowrap}
.devtable .col-ico{width:1%;white-space:nowrap}
/* 勾选组 */
.chkgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px 14px;
 margin:6px 0 4px}
.chkitem{display:flex;align-items:center;gap:6px;font-size:13px;color:#c4d8ee;cursor:pointer;
 padding:4px 6px;border:1px solid rgba(41,201,255,.18);border-radius:7px;background:rgba(9,30,62,.35)}
.chkitem:hover{border-color:rgba(41,201,255,.45)}
.chkitem.on{border-color:rgba(43,245,182,.5);background:rgba(43,245,182,.08)}
/* .frm input{width:100%} 会撑满格子，勾选框必须排除 */
.frm .chkitem input[type=checkbox]{width:auto;margin:0;flex:0 0 auto;padding:0}
.chkgroup{margin:14px 0 4px}
/* 在 .frm 的 grid 里独占整行，不与其它字段并排 */
.frm > .chkgroup{grid-column:1/-1}
.chkgroup .glabel{font-size:13px;color:#8fb4dd;font-weight:600;margin-bottom:2px}
.chkgroup .ghint{font-size:11.5px;color:#7d97b8;margin-bottom:6px}
.chkitem.dis{opacity:.55;cursor:not-allowed}
.spark{vertical-align:middle}
.chart{width:100%;height:auto;background:transparent;border-radius:10px}
.chart-head{font-size:13px;color:#8fb4dd;margin:6px 0}
.lg{margin-left:12px}.lg i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:900px){.grid2{grid-template-columns:1fr}}
/* ---- 指标趋势图：时间轴 + 悬停读数 ---- */
.chartwrap{position:relative;margin:2px 0 6px}
.chart .cxline{stroke:#41c7ff;stroke-width:1;stroke-dasharray:4 3;opacity:.9}
.chart .cdot{stroke-width:2}
.chart .band{opacity:.22}
.chart .xtick{stroke:#16345c;stroke-width:1}
.chart .xlab{font-size:10px;fill:#7d97b8}
.chart .ylabel{font-size:10px;fill:#7d97b8}
.ctip{position:absolute;left:0;top:0;z-index:40;pointer-events:none;opacity:0;
 background:rgba(6,20,42,.96);border:1px solid rgba(41,201,255,.45);border-radius:8px;
 padding:7px 10px;font-size:12px;color:#d7e6f7;box-shadow:0 8px 22px rgba(0,0,0,.45);white-space:nowrap}
.ctip .ct{color:#8fb4dd;margin-bottom:3px}
.ctip b{color:#eaf6ff}
/* ---- 图表时间范围选择 ---- */
.rangebar{display:flex;gap:9px;align-items:center;flex-wrap:wrap;margin:12px 0 16px;
 padding:10px 14px;background:rgba(8,26,54,.5);border:1px solid rgba(41,201,255,.16);border-radius:10px}
.rangebar .chip{cursor:pointer;font-size:12.5px;padding:4px 11px;border-radius:999px;text-decoration:none;
 border:1px solid rgba(41,201,255,.28);color:#9db8d9;background:rgba(41,201,255,.05);white-space:nowrap}
.rangebar .chip:hover{background:rgba(41,201,255,.16);color:#eaf6ff}
.rangebar .chip.on{background:rgba(41,201,255,.22);color:#eaf6ff;border-color:rgba(41,201,255,.65)}
.rangefrm{display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.rangefrm input[type=datetime-local]{background:#061528;color:#d7e6f7;border:1px solid rgba(41,201,255,.3);
 border-radius:8px;padding:5px 8px;font-size:12.5px;font-family:inherit;color-scheme:dark}
.shots{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}
.shot{overflow:hidden;box-shadow:0 8px 26px rgba(0,0,0,.28)}
.shot img{width:100%;display:block;background:#000}
.shot .cap{padding:7px 10px;font-size:12px;color:#8fb4dd}
/* ---- 截图库：按组分页 ---- */
.shotgrp{margin:18px 0 6px}
.shotgrp h3{font-size:14px;color:#cfe4fb;margin:0 0 10px;display:flex;align-items:center;gap:10px}
.shotgrp h3 .muted{font-weight:400;font-size:12px}
.shotbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:10px 0}
.shot-anom{border:1px solid rgba(255,92,104,.55);box-shadow:0 0 14px rgba(255,92,104,.18)}
.shot-anom .cap b{color:#ff9aa2}
.xrow{display:flex;gap:4px;padding:0 6px 6px;flex-wrap:wrap}
.xshot{display:block;width:56px;height:36px;overflow:hidden;border-radius:4px;border:1px solid rgba(41,201,255,.25)}
.xshot img{width:100%;height:100%;object-fit:cover;display:block}
.xshot:hover{border-color:#41c7ff}
form.cfg{padding:18px;box-shadow:0 8px 26px rgba(0,0,0,.28)}
.frm{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.frm label{display:block;font-size:12px;color:#8fb4dd;margin-bottom:3px}
.frm input,.frm select{width:100%;padding:7px 9px;background:rgba(4,16,38,.65);
 border:1px solid rgba(41,201,255,.28);border-radius:7px;font-size:13px;color:#d7e6f7}
.frm input:focus,.frm select:focus{outline:none;border-color:#29c9ff;box-shadow:0 0 8px rgba(41,201,255,.35)}
.frm input:disabled,.frm select:disabled{background:rgba(9,30,62,.5);color:#62809f}
button{margin-top:16px;background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;border:0;
 border-radius:8px;padding:9px 20px;font-size:14px;cursor:pointer;
 box-shadow:0 0 14px rgba(18,183,255,.4)}
button:hover{filter:brightness(1.15)}
.btn-sm{margin:0;padding:4px 10px;font-size:12px;border-radius:6px;
 background:rgba(41,201,255,.10);color:#39c6ff;border:1px solid rgba(41,201,255,.3)}
.btn-sm:hover{background:rgba(41,201,255,.22)}
.btn-danger{background:rgba(255,92,104,.12);color:#ff7b85;border:1px solid rgba(255,92,104,.4)}
.btn-danger:hover{background:rgba(255,92,104,.24)}
.btn-ok{background:rgba(43,245,182,.10);color:#2bf5b6;border:1px solid rgba(43,245,182,.35)}
.btn-ok:hover{background:rgba(43,245,182,.2)}
.act{display:flex;gap:6px;align-items:center;flex-wrap:nowrap}
.act>*{white-space:nowrap}
.act{min-width:max-content}
.act form{margin:0}
.flash{background:rgba(43,245,182,.1);color:#2bf5b6;border:1px solid rgba(43,245,182,.3);
 padding:9px 14px;border-radius:8px;margin-bottom:14px}
.flash.err{background:rgba(255,92,104,.1);color:#ff7b85;border:1px solid rgba(255,92,104,.35)}
.empty{color:#7d97b8;padding:16px}
.tag{font-size:11px;color:#8aa3c4;border:1px solid rgba(41,201,255,.3);border-radius:5px;
 padding:0 5px;margin-left:4px;background:rgba(41,201,255,.06)}
details.addbox{padding:14px 18px;margin-bottom:14px;box-shadow:0 8px 26px rgba(0,0,0,.28)}
details.addbox summary{cursor:pointer;font-weight:600;color:#39c6ff;font-size:14px}
details.addbox[open] summary{margin-bottom:12px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.tabs a{padding:4px 12px;border-radius:16px;font-size:13px;color:#39c6ff}
.tabs a.on{background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;
 border-color:rgba(41,201,255,.6);box-shadow:0 0 12px rgba(18,183,255,.4)}
.hintbox{background:rgba(255,182,72,.07);border:1px solid rgba(255,182,72,.35);color:#ffd394;
 border-radius:8px;padding:10px 14px;font-size:12.5px;margin:10px 0}
/* 饼图：一行两个 · 发光圆环卡片 */
.pies{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-bottom:6px}
@media(max-width:900px){.pies{grid-template-columns:1fr}}
.piecard{padding:14px 16px;box-shadow:0 8px 26px rgba(0,0,0,.28);position:relative;overflow:hidden}
.piecard::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;
 background:linear-gradient(180deg,rgba(41,201,255,.0),rgba(41,201,255,.55),rgba(41,201,255,.0))}
.piecard.bad::before{background:linear-gradient(180deg,rgba(255,92,104,0),rgba(255,92,104,.8),rgba(255,92,104,0));
 box-shadow:0 0 14px rgba(255,92,104,.5)}
.piecard.warn::before{background:linear-gradient(180deg,rgba(255,182,72,0),rgba(255,182,72,.8),rgba(255,182,72,0));
 box-shadow:0 0 14px rgba(255,182,72,.45)}
.piecard .pchd{display:flex;align-items:center;gap:8px;font-size:14px;font-weight:600;
 color:#eaf6ff;margin-bottom:6px}
.piecard .pchd a{margin-left:auto;font-size:12px;font-weight:400}
.piewrap{display:flex;align-items:center;gap:18px}
.piesvg{flex:0 0 auto;filter:drop-shadow(0 0 9px rgba(41,201,255,.28))}
.pielegend{display:flex;flex-direction:column;gap:9px;min-width:118px}
/* 图例参照「设备」卡片：竖条色块 + 标签 + 数值 */
.pielegend .pl{display:flex;align-items:center;gap:9px;font-size:12.5px;color:#9db8d9}
.pielegend .pl i{width:3px;height:15px;border-radius:1.5px;flex:0 0 auto;
 box-shadow:0 0 7px currentColor}
.pielegend .pl b{margin-left:auto;color:#eaf6ff;font-weight:600;font-size:14px}
/* 底部「故障设备」行（仿参考图） */
.piefoot{margin-top:10px;padding:6px 12px;border-radius:8px;font-size:12.5px;
 display:flex;align-items:center;gap:8px}
.piefoot.bad{background:rgba(255,92,104,.09);color:#ff8b93;border:1px solid rgba(255,92,104,.3)}
.piefoot.ok{background:rgba(43,245,182,.06);color:#5fd9b6;border:1px solid rgba(43,245,182,.2)}
tr.clickable{cursor:pointer}
tr.clickable:hover td{background:rgba(41,201,255,.08)}
tr.clickable a{font-weight:500}
/* 列宽拖拽调整 */
table thead th{position:relative}
th .colres{position:absolute;top:0;right:-2px;width:8px;height:100%;cursor:col-resize;
 user-select:none;z-index:3}
th .colres:hover{background:rgba(41,201,255,.4)}
table.colfixed{table-layout:fixed;width:100%}
td.nowrap{white-space:nowrap}
/* 登录页 */
body.login-body{background:radial-gradient(900px 420px at 75% 0%,#0d3568 0%,transparent 60%),
 linear-gradient(160deg,#04122e 0%,#062045 55%,#04122e 100%);min-height:100vh;
 display:flex;align-items:center;justify-content:center;padding:20px}
.login-card{background:linear-gradient(160deg,rgba(13,40,82,.9),rgba(7,24,52,.92));
 border:1px solid rgba(41,201,255,.28);border-radius:16px;padding:32px 30px;width:100%;
 max-width:390px;box-shadow:0 18px 50px rgba(0,0,0,.5),0 0 30px rgba(41,201,255,.12)}
.login-card h1{font-size:19px;margin:0 0 4px;color:#eaf6ff;
 text-shadow:0 0 14px rgba(41,201,255,.55)}
.login-card .sub{color:#7d97b8;font-size:13px;margin-bottom:20px}
.login-card label{display:block;font-size:12px;color:#8fb4dd;margin-bottom:12px}
.login-card input{width:100%;padding:10px 12px;background:rgba(4,16,38,.65);
 border:1px solid rgba(41,201,255,.28);border-radius:8px;font-size:14px;margin-top:4px;color:#d7e6f7}
.login-card input:focus{outline:none;border-color:#29c9ff;box-shadow:0 0 8px rgba(41,201,255,.35)}
.login-card button{width:100%;margin-top:8px;padding:11px;font-size:15px}
.login-card .err{background:rgba(255,92,104,.12);color:#ff7b85;border:1px solid rgba(255,92,104,.4);
 padding:8px 12px;border-radius:8px;font-size:12.5px;margin-bottom:14px}
.login-card .hint{margin-top:16px;color:#7d97b8;font-size:12px;text-align:center}
.login-card .mfaBox{background:rgba(43,245,182,.06);border:1px solid rgba(43,245,182,.32);
 border-radius:12px;padding:16px 14px;margin-bottom:14px}
.login-card .mfaTitle{font-size:15px;color:#2bf5b6;margin-bottom:8px;font-weight:600}
.login-card .mfaBox .muted{color:#8fb4dd}
.login-card .mfaBox input{letter-spacing:6px;font-size:18px;text-align:center}
.login-card .mfaBox button{background:linear-gradient(90deg,#29c9ff,#2bf5b6);color:#04122e;font-weight:700;
 border:none;border-radius:8px;cursor:pointer;margin-top:4px}
.login-card .mfaBox button:hover{filter:brightness(1.08)}
.login-card .ghostbtn{width:100%;margin-top:10px;padding:9px;font-size:12.5px;font-weight:400;
 background:transparent;color:#8fb4dd;border:1px solid rgba(43,245,182,.28);border-radius:8px;cursor:pointer}
.login-card .ghostbtn:hover{color:#2bf5b6;border-color:rgba(43,245,182,.55);filter:none}
/* 验证码行 */
.login-card .caprow{display:flex;align-items:center;gap:8px;margin-top:4px}
.login-card .caprow input{width:auto;flex:1 1 auto;min-width:0;margin-top:0;letter-spacing:3px;
 font-size:16px;text-transform:uppercase}
.login-card .caprow img{height:42px;border-radius:8px;cursor:pointer;
 border:1px solid rgba(41,201,255,.3);background:#0a1e3f;flex:0 0 auto}
.login-card .caprow .chg{font-size:12px;color:#39c6ff;cursor:pointer;white-space:nowrap;
 text-decoration:none;flex:0 0 auto}
/* 权限勾选 */
label.ck{display:inline-flex;align-items:center;gap:5px;margin:4px 14px 4px 0;
 font-size:13.5px;color:#c4d8ee;cursor:pointer}
label.ck input{width:auto;margin:0;accent-color:#12b7ff}
.login-card input[readonly]{background:rgba(9,30,62,.5);cursor:text}
/* 钉钉扫码登录 */
.orr{display:flex;align-items:center;gap:10px;margin:14px 0 10px;color:#7d97b8;font-size:12px}
.orr:before,.orr:after{content:"";flex:1;height:1px;background:rgba(41,201,255,.22)}
a.ddbtn{display:flex;align-items:center;justify-content:center;gap:8px;
 background:linear-gradient(135deg,#1f7bf0,#2fa8ff);color:#fff;border-radius:9px;
 padding:10px 12px;font-size:14px;font-weight:600;text-decoration:none;
 box-shadow:0 6px 18px rgba(31,123,240,.35)}
a.ddbtn:hover{filter:brightness(1.08)}
.ddsub{text-align:center;font-size:11.5px;margin-top:7px}
/* 导航角标 + 告警中心 */
nav .badge{background:#e5484d;color:#fff;border-radius:9px;padding:0 6px;font-size:11px;
 margin-left:3px;font-weight:700}
.alrow-act button{font-size:12px;padding:3px 9px}
.pill.acked{background:rgba(43,245,182,.15);color:#2bf5b6;border-color:rgba(43,245,182,.4)}
.lvfilter{display:flex;gap:8px;margin:10px 0 4px;flex-wrap:wrap}
/* 3D 拓扑 */
.topobar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 8px}
.topobar .muted{font-size:12.5px}
.topobar select{background:#0d2649;color:#d7e6f7;border:1px solid rgba(41,201,255,.32);
 border-radius:6px;padding:3px 7px;font-size:12.5px;margin-left:4px}
.c3dwrap{position:relative;width:100%;border:1px solid rgba(41,201,255,.22);
 border-radius:12px;overflow:hidden;background:#061529;box-shadow:0 10px 34px rgba(0,0,0,.42)}
.tip3d{position:absolute;display:none;pointer-events:none;z-index:20;max-width:280px;
 padding:7px 10px;border-radius:9px;font-size:12.5px;line-height:1.5;
 background:rgba(6,21,41,.94);border:1px solid rgba(65,190,255,.5);color:#dceaf9;
 box-shadow:0 8px 22px rgba(0,0,0,.5)}
.info3d{position:absolute;display:none;right:12px;top:12px;width:310px;max-height:78%;
 overflow:auto;z-index:20;padding:12px 13px;border-radius:11px;font-size:12.5px;
 background:rgba(6,21,41,.95);border:1px solid rgba(65,190,255,.45);color:#dceaf9;
 box-shadow:0 12px 30px rgba(0,0,0,.55)}
/* ⚠ 必须有这条：JS 用 classList.add('open') 显示详情面板。
   之前漏了 → 点击节点只出 tooltip、详情面板 display 永远 none，
   整网架构/3D 拓扑/端口面板三处都点不开（历史遗留 bug）。 */
.info3d.open{display:block}
.info3d .hd{display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap}
.info3d .hd a{margin-left:auto}
.info3d table.kv{width:auto;border:none;box-shadow:none;background:none}
.info3d table.kv td{padding:3px 8px 3px 0;border:none;font-size:12.5px;background:none}
.info3d .sub{margin:9px 0 4px;color:#8fb4dd;font-weight:600}
.info3d tr.upd>td{background:rgba(43,245,182,.10)}
.info3d tr.upd>td:first-child{box-shadow:inset 2px 0 0 #2bf5b6}
.pill.upd{background:rgba(43,245,182,.16);color:#2bf5b6;border-color:rgba(43,245,182,.45);
 font-size:10.5px;padding:0 5px}
.freshbar{margin:7px 0 2px;padding:5px 7px;border-radius:7px;font-size:11.5px;line-height:1.5;
 background:rgba(41,201,255,.08);color:#a9c3e2}
.peer{padding:5px 7px;border-radius:8px;margin-bottom:4px;background:rgba(41,201,255,.07)}
.legend{display:flex;gap:14px;flex-wrap:wrap;margin:10px 0 0;font-size:12.5px;color:#9db8d9}
.legend .lg{display:inline-flex;align-items:center;gap:6px}
/* VLAN 页：图例可点（开关图层）+ 两个筛选下拉 + 状态行 */
.legend .lg.tog{cursor:pointer;border-radius:7px;padding:3px 8px;
 border:1px solid transparent;transition:background .15s,border-color .15s}
.legend .lg.tog:hover{background:rgba(41,201,255,.13);border-color:rgba(41,201,255,.35)}
.legend .lg.tog.off{opacity:.42;text-decoration:line-through;background:rgba(120,140,170,.12)}
.vlanbar{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:10px 0 0;
 font-size:12.5px;color:#9db8d9}
.vlanbar label{display:inline-flex;align-items:center;gap:6px}
.vlanbar select{background:#0d2649;color:#d7e6f7;border:1px solid rgba(41,201,255,.32);
 border-radius:7px;padding:5px 9px;font-size:12.5px;font-family:inherit;max-width:300px}
#vlanstat{flex:1 1 100%;color:#8fb4dd}
.legend i{width:11px;height:11px;border-radius:3px;display:inline-block}
/* ARP / 流量页 */
.kpi{display:flex;gap:14px;flex-wrap:wrap;margin:12px 0 6px}
.kpi .card{flex:1 1 190px;margin:0}
.kpi .big{font-size:22px;font-weight:700;color:#eaf6ff;margin:2px 0 4px}
.tpbar{display:inline-block;width:74px;height:7px;border-radius:4px;
 background:rgba(41,201,255,.15);vertical-align:middle;margin-right:6px;overflow:hidden}
.tpbar i{display:block;height:100%;background:linear-gradient(90deg,#0e6fd8,#12b7ff)}
.mono{font-family:Consolas,"Courier New",monospace}
/* ARP 页：实时检测状态条（预加载 / 检测中 / 已加载实时内容） */
.arpbar{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin:10px 0 4px;
 padding:7px 11px;border-radius:9px;font-size:12.5px;color:#a9c3e2;
 background:rgba(41,201,255,.07);border:1px solid rgba(41,201,255,.22)}
.arpbar .arpright{margin-left:auto;display:inline-flex;gap:6px;align-items:center}
.arpbar .arpdiff{display:inline-flex;gap:5px;flex-wrap:wrap}
.arpbar a{color:#7fd0ff}
.arpdot{width:9px;height:9px;border-radius:50%;display:inline-block;background:#8aa3c4;
 box-shadow:0 0 0 3px rgba(138,163,196,.15);flex:0 0 auto}
.arpdot.busy{background:#ffb648;box-shadow:0 0 0 3px rgba(255,182,72,.18);
 animation:arppulse 1.1s ease-in-out infinite}
.arpdot.load{background:#29c9ff;box-shadow:0 0 0 3px rgba(41,201,255,.2);
 animation:arppulse 1.1s ease-in-out infinite}
.arpdot.ok,.arpdot.done{background:#2bf5b6;box-shadow:0 0 0 3px rgba(43,245,182,.18)}
.arpdot.warn{background:#ff7b85;box-shadow:0 0 0 3px rgba(255,92,104,.18)}
.arpdot.wait{background:#ffb648;box-shadow:0 0 0 3px rgba(255,182,72,.18)}
@keyframes arppulse{0%,100%{opacity:1}50%{opacity:.35}}
.pill.diff{background:rgba(255,182,72,.12);color:#ffb648;border:1px solid rgba(255,182,72,.35);
 font-size:11px;padding:0 6px}
.pill.live{background:rgba(41,201,255,.16);color:#7fd0ff;border:1px solid rgba(41,201,255,.4);
 font-size:10.5px;padding:0 5px}
/* 整网架构页：域标签（可多选）/ 层选择 / 通道健康 / 统计条 */
.nmchips{display:inline-flex;gap:6px;flex-wrap:wrap}
.nmchip{cursor:pointer;font-size:12px;padding:3px 10px;border-radius:999px;
 border:1px solid rgba(41,201,255,.28);color:#9db8d9;background:rgba(41,201,255,.05);
 white-space:nowrap;user-select:none}
.nmchip:hover{background:rgba(41,201,255,.14)}
.nmchip.on{background:rgba(41,201,255,.22);color:#eaf6ff;border-color:rgba(41,201,255,.7)}
  .legend .lg.tog.on{background:rgba(41,201,255,.22);color:#eaf6ff;border-color:rgba(41,201,255,.7)}
.nmchans{margin:8px 0 2px;padding:7px 10px;border-radius:9px;font-size:12px;color:#9db8d9;
 background:rgba(41,201,255,.06);border:1px solid rgba(41,201,255,.18);
 display:flex;gap:14px;flex-wrap:wrap;align-items:center}
.nmchans .nmch{display:inline-flex;align-items:center;gap:5px}
.nmchans .nmch i{width:9px;height:9px;border-radius:50%;display:inline-block}
#nmstat{flex:1 1 100%;color:#8fb4dd;font-size:12.5px}
#selnmlayer{background:#0d2649;color:#d7e6f7;border:1px solid rgba(41,201,255,.32);
 border-radius:7px;padding:5px 9px;font-size:12.5px;font-family:inherit}
#nminput{width:190px;padding:5px 9px;border:1px solid rgba(41,201,255,.3);border-radius:7px;
 background:#061528;color:#d7e6f7;font-size:12.5px;font-family:inherit}
#nminput:focus{outline:none;border-color:#29c9ff}
/* Nginx 服务操作按钮区 */
.opbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0 6px}
.opbar .muted{font-size:12px}
button.tb.warn{background:linear-gradient(135deg,#d97706,#f59e0b);border-color:rgba(245,158,11,.6)}
/* 名称内联编辑 */
.nm-edit{text-decoration:none;font-size:12.5px;opacity:.55;margin-left:4px}
.nm-edit:hover{opacity:1}
.nmbox{display:inline-flex;gap:5px;align-items:center}
.nmin{width:150px;padding:3px 7px;border:1px solid rgba(41,201,255,.5);border-radius:6px;
 background:#0d2649;color:#eaf6ff;font-size:12.5px}
.nmin:focus{outline:none;border-color:#29c9ff}
/* 账号管理：逐模块权限下拉 */
.ck{padding:5px 10px 5px 0}
.ck select{background:#0d2649;color:#d7e6f7;border:1px solid rgba(41,201,255,.32);
 border-radius:6px;padding:3px 6px;font-size:12.5px;margin-left:4px}
.ck select:focus{outline:none;border-color:#29c9ff}
/* ---------- 交换机 3D 端口面板 ---------- */
.sw3d{perspective:1200px;margin:14px 0 6px;display:flex;justify-content:center}
.swpanel{background:linear-gradient(160deg,#12305e 0%,#0b1f42 60%,#091733 100%);
 border:1px solid rgba(41,201,255,.35);border-radius:14px;padding:16px 18px;
 box-shadow:0 24px 60px rgba(0,0,0,.55),0 0 26px rgba(41,201,255,.18),inset 0 1px 0 rgba(255,255,255,.08);
 transform-style:preserve-3d;transition:transform .08s linear;max-width:960px;width:100%}
.swhead{display:flex;align-items:baseline;gap:12px;margin-bottom:12px;transform:translateZ(18px)}
.swhead .swname{font-size:16px;font-weight:700;color:#eaf6ff;text-shadow:0 0 10px rgba(41,201,255,.5)}
.swhead .swmeta{font-size:12px;color:#7d97b8}
.swhead .swled{margin-left:auto;display:flex;gap:14px;font-size:11.5px;color:#9db8d9}
.swhead .swled i{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:4px}
.swrow{display:grid;gap:9px;margin-bottom:9px;transform:translateZ(10px)}
.port{position:relative;border-radius:7px;padding:7px 5px 5px;text-align:center;cursor:default;
 background:linear-gradient(180deg,#1a3f74,#122a52);border:1px solid rgba(41,201,255,.25);
 transition:transform .15s,box-shadow .15s;user-select:none}
.port b{display:block;font-size:10.5px;color:#8fb4dd;font-weight:600}
.port i{display:block;height:5px;border-radius:2px;margin-top:4px;font-style:normal}
.port.up{border-color:rgba(43,245,182,.6)}
.port.up i{background:#2bf5b6;box-shadow:0 0 9px #2bf5b6}
.port.up b{color:#5fd9b6}
.port.down i{background:#3a5780;box-shadow:none}
.port.admdown{opacity:.45;filter:grayscale(.6)}
.port:hover{transform:translateZ(26px) scale(1.08);box-shadow:0 10px 22px rgba(0,0,0,.5),0 0 14px rgba(41,201,255,.45);z-index:5}
.port .tip{position:absolute;bottom:calc(100% + 8px);left:50%;transform:translateX(-50%);
 background:#0a1e3f;border:1px solid rgba(41,201,255,.4);color:#d7e6f7;font-size:11.5px;
 padding:7px 10px;border-radius:8px;white-space:pre;display:none;z-index:9;
 box-shadow:0 10px 26px rgba(0,0,0,.6);min-width:150px;text-align:left}
.port:hover .tip{display:block}
.port.upd{box-shadow:0 0 0 2px rgba(43,245,182,.85),0 0 12px rgba(43,245,182,.5)}
.port.upd::after{content:'↻';position:absolute;top:2px;right:4px;font-size:10px;
 color:#2bf5b6;font-weight:700}
#swportinfo b{color:#2bf5b6}
.swsfp{margin-top:6px;padding-top:10px;border-top:1px dashed rgba(41,201,255,.25);transform:translateZ(10px)}
.swsfp .port{padding:12px 14px}
/* ---------- Nginx 编辑器 / 通用终端 ---------- */
.mono{font-family:Consolas,"Courier New",monospace;font-size:12.5px}
pre.term{background:#061528;border:1px solid rgba(41,201,255,.25);border-radius:10px;
 padding:12px 14px;max-height:420px;overflow:auto;font-family:Consolas,monospace;
 font-size:12.5px;color:#b9d4ee;white-space:pre-wrap;word-break:break-all}
textarea.confed{width:100%;min-height:380px;background:#061528;color:#cfe7ff;
 border:1px solid rgba(41,201,255,.3);border-radius:10px;padding:12px;font-family:Consolas,monospace;
 font-size:12.5px;line-height:1.55;tab-size:4}
textarea.confed:focus,textarea.cmdin:focus{outline:none;border-color:#29c9ff}
.confmeta{font-size:12px;color:#7d97b8;margin:4px 0 8px}
.filelist td{font-size:12.5px}
tr.editing>td{background:rgba(41,201,255,.10);font-weight:600}
tr.editrow>td{padding:0 0 14px 14px;background:rgba(41,201,255,.05);
 border-left:3px solid #29c9ff}
.edbox{max-width:1180px}
.edhd{display:flex;align-items:center;gap:10px;font-size:13px;color:#cfe7ff;margin:8px 0 4px}
.edhd b{font-family:Consolas,monospace;font-weight:600;color:#9fd8ff}
.edclose{margin-left:auto;text-decoration:none}
.btn-sm{font-size:12px;padding:3px 9px;border-radius:6px;border:1px solid rgba(41,201,255,.35);
 color:#9fd8ff;text-decoration:none;display:inline-block;background:rgba(41,201,255,.07)}
.btn-sm:hover{background:rgba(41,201,255,.18);color:#eaf6ff}
button.tb{font-size:13px;padding:7px 14px;border-radius:8px;border:1px solid rgba(41,201,255,.4);
 background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;cursor:pointer;margin-right:8px}
button.tb.ghost{background:transparent;color:#9fd8ff}
button.tb.ghost:hover{background:rgba(41,201,255,.12)}
textarea.cmdin{width:100%;min-height:88px;background:#061528;color:#d7e6f7;
 border:1px solid rgba(41,201,255,.3);border-radius:10px;padding:10px 12px;
 font-family:Consolas,monospace;font-size:13px}
/* ---------- AI 浮动助手（全站右下角） ---------- */
#aifab{position:fixed;right:22px;bottom:22px;width:58px;height:58px;border-radius:50%;
 cursor:pointer;z-index:60;overflow:hidden;
 background:#0b2144 url(/img/ai-robot.png) center/cover no-repeat;
 border:2px solid rgba(41,201,255,.65);
 box-shadow:0 10px 26px rgba(0,0,0,.5),0 0 18px rgba(41,201,255,.5);
 transition:transform .15s,box-shadow .15s}
#aifab::after{content:"";position:absolute;inset:0;border-radius:50%;
 box-shadow:inset 0 0 12px rgba(41,201,255,.35)}
#aifab:hover{transform:scale(1.08);box-shadow:0 12px 30px rgba(0,0,0,.55),0 0 24px rgba(41,201,255,.75)}
#aifab .dot{position:absolute;right:3px;top:3px;width:11px;height:11px;border-radius:50%;
 background:#2bf5b6;border:2px solid #06203f;box-shadow:0 0 8px #2bf5b6}
.aiava{width:22px;height:22px;border-radius:50%;object-fit:cover;
 border:1px solid rgba(41,201,255,.55);flex:0 0 auto}
#aipanel{position:fixed;right:22px;bottom:88px;width:400px;max-width:calc(100vw - 32px);
 height:min(640px,74vh);display:none;flex-direction:column;z-index:61;
 background:linear-gradient(160deg,rgba(13,40,82,.97),rgba(7,24,52,.98));
 border:1px solid rgba(41,201,255,.35);border-radius:14px;overflow:hidden;
 box-shadow:0 20px 50px rgba(0,0,0,.55)}
#aipanel.open{display:flex}
#aipanel .aihd{display:flex;align-items:center;gap:8px;padding:11px 14px;
 border-bottom:1px solid rgba(41,201,255,.22);color:#eaf6ff;font-size:14px;font-weight:600}
#aipanel .aihd .sub{margin-left:auto;font-size:11.5px;color:#7d97b8;font-weight:400}
#aipanel .aihd .x{cursor:pointer;color:#8fb4dd;font-size:15px;padding:2px 4px}
#aipanel .aihd .x:hover{color:#fff}
#aipanel .aimsgs{flex:1 1 auto;overflow-y:auto;padding:12px;display:flex;
 flex-direction:column;gap:10px}
#aipanel .aisend{display:flex;gap:8px;padding:10px 12px;
 border-top:1px solid rgba(41,201,255,.22)}
#aipanel .aisend textarea{flex:1;min-height:52px;max-height:120px;background:#061528;color:#d7e6f7;
 border:1px solid rgba(41,201,255,.3);border-radius:9px;padding:8px 10px;font-size:13px;
 font-family:inherit;resize:vertical}
#aipanel .aisend button{align-self:flex-end}
@media print{#aifab,#aipanel{display:none!important}}
/* ============ 总览：点数字看设备明细 ============ */
.piesvg .clic{cursor:pointer}
.piesvg .clic:hover{opacity:.85}
.piecard .pchd .tip{font-size:11.5px;color:#7d97b8;font-weight:400;margin-left:2px}
.pielegend .pl.clic{cursor:pointer;border-radius:6px;padding:2px 7px;margin:-2px -7px;transition:background .15s}
.pielegend .pl.clic:hover{background:rgba(41,201,255,.13)}
.dvmask{position:fixed;inset:0;background:rgba(2,10,24,.66);display:none;z-index:60;
 align-items:center;justify-content:center;padding:22px}
.dvmask.open{display:flex}
.dvbox{width:min(1040px,97vw);max-height:88vh;display:flex;flex-direction:column;
 background:linear-gradient(165deg,#07203f,#04142c);border:1px solid rgba(41,201,255,.35);
 border-radius:14px;box-shadow:0 24px 60px rgba(0,0,0,.6);overflow:hidden}
.dvhd{display:flex;align-items:center;gap:10px;padding:13px 16px;font-size:15px;
 font-weight:600;border-bottom:1px solid rgba(41,201,255,.22)}
.dvhd .x{margin-left:auto;cursor:pointer;color:#8fb4dd;font-size:16px;padding:0 4px}
.dvhd .x:hover{color:#fff}
.dvbar{display:flex;gap:9px;align-items:center;flex-wrap:wrap;padding:10px 16px;
 border-bottom:1px solid rgba(41,201,255,.14)}
.dvbar input{background:#061528;color:#d7e6f7;border:1px solid rgba(41,201,255,.3);
 border-radius:8px;padding:6px 10px;font-size:13px;min-width:190px;font-family:inherit}
.dvbar .chip{cursor:pointer;font-size:12.5px;padding:4px 11px;border-radius:999px;
 border:1px solid rgba(41,201,255,.28);color:#9db8d9;background:rgba(41,201,255,.05);white-space:nowrap}
.dvbar .chip.on{background:rgba(41,201,255,.2);color:#eaf6ff;border-color:rgba(41,201,255,.65)}
.dvbody{overflow:auto;padding:6px 16px 16px}
.dvbody table{margin-top:8px}
.dvbody td{font-size:13px}
.dvsub{font-size:12.5px;color:#8fb4dd;margin-left:auto}

/* ---- Nginx 配置内容检索 ---- */
.ngsearch{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0}
.ngsearch input[type=search]{background:#0b1e3d;border:1px solid #1f4d7a;color:#eaf6ff;
  border-radius:8px;padding:7px 10px;min-width:min(520px,70vw)}
.ngsearch select{background:#0b1e3d;border:1px solid #1f4d7a;color:#eaf6ff;border-radius:8px;padding:6px 8px}
.ngindex{font-size:12px;color:#8fb4dd;margin:-4px 0 10px}
mark{background:rgba(43,245,182,.22);color:#eaf6ff;border-bottom:1px solid #2bf5b6;padding:0 1px;border-radius:2px}
.hitline{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12.5px;
  white-space:pre-wrap;word-break:break-all;color:#d7e6f7}
.hitfile{font-weight:600;color:#39c6ff}
.hitline-no{color:#7d97b8;font-variant-numeric:tabular-nums}
"""

TPL = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} · {{ platform }}</title><link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="icon" type="image/png" sizes="192x192" href="/favicon-192.png"><link rel="icon" type="image/x-icon" href="/favicon.ico" sizes="any"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#04122e"><style>{{ css|safe }}</style></head><body>
<div class="top"><div class="wrap"><h1><img class="blogo" src="/favicon-192.png" alt="">{{ platform }}</h1>
<nav>
<a href="/" class="{{ 'on' if page=='home' }}">总览</a>
{%- if user and (user.role=='admin' or perms) %}
<a href="/netmap" class="{{ 'on' if page=='netmap' }}">整网架构</a>
{%- endif %}
{%- for d,n in domains.items() %}
{%- if user and (user.role=='admin' or d in perms) %}
{%- if d == 'switch' %}
<details class="navgrp"><summary class="{{ 'on' if page in ('switch','arp','topo','vlan','mac') }}"><span>交换机</span><i class="caret"></i></summary><div class="navmenu"><a href="/domain/switch" class="{{ 'on' if page=='switch' }}">交换机设备</a><a href="/arp" class="{{ 'on' if page=='arp' }}">ARP / 对外流量</a><a href="/topo" class="{{ 'on' if page=='topo' }}">3D 网络拓扑</a><a href="/vlan" class="{{ 'on' if page=='vlan' }}">VLAN 关系图</a><a href="/mac" class="{{ 'on' if page=='mac' }}">MAC 地址登记</a></div></details>
{%- elif d == 'exhibition' %}
<details class="navgrp"><summary class="{{ 'on' if page in ('exhibition','exhibition_log') }}"><span>{{ n }}</span><i class="caret"></i></summary><div class="navmenu"><a href="/domain/exhibition" class="{{ 'on' if page=='exhibition' }}">展厅大屏</a><a href="/exhibition/log" class="{{ 'on' if page=='exhibition_log' }}">事件日志</a></div></details>
{%- else %}
<a href="/domain/{{ d }}" class="{{ 'on' if page==d }}">{{ n }}</a>
{%- endif %}
{%- endif %}
{%- endfor %}
<a href="/alerts" class="{{ 'on' if page=='alerts' }}">告警中心{% if alert_n %}<span class="badge">{{ alert_n }}</span>{% endif %}</a>
{%- if user and (user.role=='admin' or 'dns' in perms) %}
<a href="/dns" class="{{ 'on' if page=='dns' }}">DNS 管理</a>
{%- endif %}
{%- if user and (user.role=='admin' or 'nginx' in perms) %}
<a href="/nginx" class="{{ 'on' if page=='nginx' }}">Nginx</a>
{%- endif %}
{%- if user and (user.role=='admin' or 'vpn' in perms) %}
<a href="/vpn" class="{{ 'on' if page=='vpn' }}">VPN</a>
{%- endif %}
{%- if user and (user.role=='admin' or 'portal' in perms) %}
<a href="/portal" class="{{ 'on' if page=='portal' }}">平台跳转</a>
{%- endif %}
{%- if user and user.role=='admin' %}
<details class="navgrp"><summary class="{{ 'on' if page in ('devices','config','users','userlog') }}"><span>系统管理</span><i class="caret"></i></summary><div class="navmenu"><a href="/devices" class="{{ 'on' if page=='devices' }}">设备管理</a><a href="/config" class="{{ 'on' if page=='config' }}">配置</a><a href="/users" class="{{ 'on' if page=='users' }}">账号管理</a><a href="/user-log" class="{{ 'on' if page=='userlog' }}">用户操作日志</a></div></details>
{%- endif %}
</nav>
{% if user %}<div class="who">{{ user.display_name or user.username }}
<span class="pill {{ 'ok' if user.role=='admin' else 'unk' }}">{{ roles.get(user.role, user.role) }}</span>
<a class="btn-out" href="/logout">退出</a></div>{% endif %}
</div></div>
<div class="wrap">
{% with msgs = get_flashed_messages(with_categories=true) %}{% for cat, m in msgs %}
<div class="flash {{ 'err' if cat=='error' }}">{{ m }}</div>{% endfor %}{% endwith %}
{{ body|safe }}
</div>
{% if page == 'exhibition_log' %}<script>var AI_MODEL_NAME = "{{ ai_model }}";

(function () {
  function $(id) { return document.getElementById(id); }
  var catSel = $('catSel'), kwSel = $('kwSel'), tbl = $('evTbl');
  function applyFilter() {
    var cat = catSel ? catSel.value : '';
    var kw = (kwSel && kwSel.value || '').toLowerCase();
    var rows = tbl ? tbl.tBodies[0].rows : [];
    for (var i = 0; i < rows.length; i++) {
      var ok = (!cat || rows[i].getAttribute('data-cat') === cat);
      if (ok && kw) { ok = rows[i].textContent.toLowerCase().indexOf(kw) >= 0; }
      rows[i].style.display = ok ? '' : 'none';
    }
  }
  if (catSel) { catSel.onchange = applyFilter; }
  if (kwSel) { kwSel.oninput = applyFilter; }
  var btn = $('btnAILog'), out = $('aiOut');
  if (btn) {
    btn.onclick = function () {
      btn.disabled = true; btn.textContent = '🤖 AI 分析中…';
      out.innerHTML = '<p class="plain">正在调用 AI（' + AI_MODEL_NAME + '）分析最近 24h 错误日志…</p>';
      fetch('/api/exhibition/log_ai', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
      }).then(function (r) { return r.json(); }).then(function (j) {
        btn.disabled = false; btn.textContent = '🤖 AI 分析最近 24h 错误';
        if (!j.ok) { out.innerHTML = '<p class="plain">❌ ' + (j.message || '分析失败') + '</p>'; return; }
        var div = document.createElement('div');
        div.className = 'plain'; div.innerHTML = j.reply;
        out.innerHTML = '';
        out.appendChild(div);
      }).catch(function (e) {
        btn.disabled = false; btn.textContent = '🤖 AI 分析最近 24h 错误';
        out.innerHTML = '<p class="plain">❌ 请求失败：' + e + '</p>';
      });
    };
  }
})();
</script>{% endif %}
<script>
/* 顶栏二级菜单：同一时间只展开一个，点空白处收起 */
(function () {
  var grps = document.querySelectorAll('nav details.navgrp');
  grps.forEach(function (d) {
    d.addEventListener('toggle', function () {
      if (d.open) { grps.forEach(function (o) { if (o !== d) { o.open = false; } }); }
    });
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest('nav details.navgrp')) {
      grps.forEach(function (o) { o.open = false; });
    }
  });
})();
/* 表格列宽拖拽：拖动表头右缘调整列宽，自动记忆到 localStorage（按页面+表格区分）
 * COLW_VER：内容变化（列增减 / 单元格内容变宽，比如操作列加了按钮）时 +1，
 * 让所有旧记忆一次性作废、表格回到浏览器自动布局 —— 否则旧列宽装不下新内容，
 * 最后一列会被挤成竖条（2026-09-24 交换机页踩过）。 */
(function () {
  var COLW_VER = "2";
  function key(idx) { return "colw:" + COLW_VER + ":" + location.pathname + ":" + idx; }
  function ths(tbl) { return Array.from(tbl.querySelectorAll("thead th")); }
  function apply(tbl, widths) {
    tbl.classList.add("colfixed");
    ths(tbl).forEach(function (th, i) {
      // 最后一列不套固定宽度：让它吸收剩余空间（与拖拽时的约定一致），
      // 否则操作列加按钮后旧宽度装不下，内容会被裁掉
      if (widths[i] && i < ths(tbl).length - 1) th.style.width = widths[i] + "px";
    });
  }
  function makeResizable(tbl, idx) {
    const hs = ths(tbl);
    if (hs.length < 3) return;
    const saved = localStorage.getItem(key(idx));
    if (saved) { try { apply(tbl, JSON.parse(saved)); } catch (e) {} }
    hs.forEach(function (th, i) {
      if (i === hs.length - 1) return;              // 最后一列自适应吸收余量
      const h = document.createElement("div");
      h.className = "colres";
      h.title = "拖动调整列宽";
      th.appendChild(h);
      h.addEventListener("mousedown", function (e) {
        e.preventDefault(); e.stopPropagation();
        const startX = e.clientX, startW = th.offsetWidth;
        tbl.classList.add("colfixed");
        hs.forEach(function (c, j) { if (j !== i) c.style.width = c.offsetWidth + "px"; });
        function mv(ev) {
          th.style.width = Math.max(48, startW + ev.clientX - startX) + "px";
        }
        function up() {
          document.removeEventListener("mousemove", mv);
          document.removeEventListener("mouseup", up);
          try {
            localStorage.setItem(key(idx), JSON.stringify(hs.map(function (c) { return c.offsetWidth; })));
          } catch (e) {}
        }
        document.addEventListener("mousemove", mv);
        document.addEventListener("mouseup", up);
      });
    });
  }
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("table").forEach(function (tbl, i) {
      if (tbl.querySelector("thead th")) makeResizable(tbl, i);
    });
  });
})();
</script>
<div id="aifab" title="AI 运维助手（点击展开）" onclick="aiToggle()">
  <span class="dot"></span></div>
<div id="aipanel">
  <div class="aihd"><img class="aiava" src="/img/ai-robot.png" alt="">
    AI 运维助手 <span class="sub">{{ ai_model }}</span>
    <span class="x" onclick="aiToggle()" title="收起">✕</span></div>
  <div class="aimsgs" id="aimsgs"></div>
  <div class="aisend">
    <textarea id="ain" placeholder="例如：查交换机 198.51.100.2 的当前配置 / 给 example.com 加一条 A 记录 / 看看服务器域有没有异常（Ctrl+Enter 发送）"></textarea>
    <button class="tb" onclick="aiSend()">发送</button>
  </div>
</div>
<script>
/* AI 浮动助手：内嵌全站右下角，写操作先出「确认执行」卡片再下发 */
var AIHIST = [];
function aiToggle() {
  var p = document.getElementById('aipanel');
  p.classList.toggle('open');
  var box = document.getElementById('aimsgs');
  if (p.classList.contains('open')) {
    if (!box.dataset.greet) {
      box.dataset.greet = '1';
      aiMsg('bot', '你好，我是平台 AI 助手。可以让我：查/配交换机、增删改 DNS 记录、读写 Nginx 站点配置、查各域设备状态。写操作会先生成「确认执行」卡片，点击后才真正下发（并按你的权限校验）。');
    }
    document.getElementById('ain').focus();
  }
}
function aiEsc(s) {
  var d = document.createElement('div');
  d.textContent = (s === null || s === undefined) ? '' : String(s);
  return d.innerHTML;
}
function aiMsg(cls, text, act) {
  var box = document.getElementById('aimsgs');
  var div = document.createElement('div');
  div.className = 'aimsg ' + cls;
  div.textContent = text;
  if (act) {
    var card = document.createElement('div');
    card.className = 'actcard';
    card.innerHTML = '<b>⚠️ 待执行动作：' + aiEsc(act.action) + '</b><pre>'
      + aiEsc(JSON.stringify(act.args || {}, null, 1)) + '</pre>';
    var btn = document.createElement('button');
    btn.className = 'tb';
    btn.textContent = '✅ 确认执行';
    btn.onclick = function () {
      btn.disabled = true; btn.textContent = '执行中…';
      fetch('/api/ai/exec', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: act }) })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          aiMsg('bot', (d.ok ? '✅ 执行成功：\n' : '❌ ') + (d.result || d.message || ''));
          btn.textContent = d.ok ? '已执行' : '失败';
        })
        .catch(function (e) { btn.textContent = '失败: ' + e; });
    };
    card.appendChild(btn);
    div.appendChild(card);
  }
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  return div;
}
function aiSend() {
  var t = document.getElementById('ain');
  var text = t.value.trim();
  if (!text) return;
  t.value = '';
  aiMsg('user', text);
  AIHIST.push({ role: 'user', content: text });
  if (AIHIST.length > 12) AIHIST = AIHIST.slice(-12);
  var wait = aiMsg('bot', '思考中…');
  fetch('/api/ai/chat', { method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ messages: AIHIST }) })
    .then(function (r) { return r.json(); })
    .then(function (d) {
      wait.remove();
      if (!d.ok) { aiMsg('bot', '❌ ' + (d.message || '调用失败')); return; }
      AIHIST.push({ role: 'assistant', content: d.reply || '' });
      var acts = d.actions || [];
      aiMsg('bot', d.reply || '（无内容）', acts.length ? acts[0] : null);
      acts.slice(1).forEach(function (a) { aiMsg('bot', '（另有待确认动作）', a); });
      (d.blocked || []).forEach(function (b) {
        aiMsg('bot', '⛔ 无权限动作已被平台拦截：' + (b.action || '')
          + '\n原因：' + (b.reason || '权限不足')
          + '\n如需该操作，请在「账号管理」为你的账号开通对应页面的修改权限。');
      });
    })
    .catch(function (e) { wait.remove(); aiMsg('bot', '❌ 网络错误：' + e); });
}
document.getElementById('ain').addEventListener('keydown', function (e) {
  if (e.ctrlKey && e.key === 'Enter') aiSend();
});
</script>
<script>
/* 设备管理页：长名称点击展开/收起（事件委托，避免内联 onclick 的引号转义） */
(function () {
  document.addEventListener('click', function (ev) {
    var el = ev.target;
    if (!el || !el.classList || !el.classList.contains('nm-long')) return;
    el.classList.toggle('open');
    el.textContent = el.classList.contains('open')
      ? el.getAttribute('data-full') : el.getAttribute('data-short');
  });
})();
/* 勾选「滑动测试」时实时显示时间点输入框 */
(function () {
  function sync() {
    var cb = document.querySelector("input[type=checkbox][name='watch_scroll']");
    var box = document.querySelector('.scroll-times');
    if (!cb || !box) return;
    box.style.display = cb.checked ? 'inline-block' : 'none';
  }
  document.addEventListener('change', function (ev) {
    var t = ev.target;
    if (t && t.name === 'watch_scroll') sync();
  });
  sync();
})();
</script>
</body></html>"""

LOGIN_TPL = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · {{ platform }}</title><link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="icon" type="image/png" sizes="192x192" href="/favicon-192.png"><link rel="icon" type="image/x-icon" href="/favicon.ico" sizes="any"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#04122e"><style>{{ css|safe }}</style></head><body class="login-body">
<div class="login-card">
  <h1><img class="blogo" src="/favicon-192.png" alt="">{{ platform }}</h1>
  <div class="sub">展厅 · 交换机 · 服务器 统一监控</div>
  {% if error %}<div class="err">{{ error }}</div>{% endif %}
  {% if mfa_bind %}
  <form method="post" action="/login" autocomplete="off">
  <div class="mfaBox">
    <div class="mfaTitle">📱 扫码绑定身份验证器</div>
    <div class="muted" style="font-size:12px;margin-bottom:10px">
      账号 <b>{{ username }}</b> 还没有在自己的手机上完成扫码绑定。<br>
      请用身份验证器 App 扫描下方二维码完成绑定（钉钉「工作台→更多→安全中心→身份验证器」/
      Google Authenticator / Microsoft Authenticator 均可），绑定后点击「下一步」输入动态验证码。
      {% if mfa_hint %}<br>{{ mfa_hint }}{% endif %}
    </div>
    {% if mfa_qr %}
    <div style="text-align:center;margin:8px 0">
      <img src="{{ mfa_qr|safe }}" alt="MFA 绑定二维码"
           style="width:200px;height:200px;background:#fff;border-radius:10px;padding:8px">
    </div>
    {% endif %}
    <div class="muted" style="font-size:12px;margin-bottom:10px">
      无法扫码时可在 App 内手动输入密钥：<br>
      <code style="font-size:15px;letter-spacing:1px;color:#2bf5b6;word-break:break-all">{{ mfa_secret }}</code>
    </div>
    <input type="hidden" name="mfa_stage" value="bind_next">
    <input type="hidden" name="username" value="{{ username }}">
    <input type="hidden" name="next" value="{{ next_url }}">
    <input type="hidden" name="devfp" id="devfp" value="{{ devfp }}">
    <button type="submit">我已扫码，下一步</button>
  </div>
  </form>
  {% elif mfa_required %}
  <form method="post" action="/login" autocomplete="off">
  <div class="mfaBox">
    <div class="mfaTitle">🔐 二次验证</div>
    <div class="muted" style="font-size:12px;margin-bottom:8px">
      账号 <b>{{ username }}</b> 需要输入身份验证器上的 {{ mfa_digits }} 位动态验证码
      {% if mfa_hint %}<br>{{ mfa_hint }}{% endif %}
    </div>
    <label>动态验证码
      <input name="mfacode" autocomplete="one-time-code" inputmode="numeric" maxlength="6"
             pattern="[0-9]*" required placeholder="{{ mfa_digits }} 位数字" autofocus
             style="letter-spacing:6px;font-size:18px;text-align:center">
    </label>
    <input type="hidden" name="mfa_stage" value="1">
    <input type="hidden" name="username" value="{{ username }}">
    <input type="hidden" name="next" value="{{ next_url }}">
    <input type="hidden" name="devfp" id="devfp" value="{{ devfp }}">
    <button type="submit">验 证 并 登 录</button>
  </div>
  </form>
  {% if mfa_rebind %}
  <form method="post" action="/login" autocomplete="off">
  <input type="hidden" name="mfa_stage" value="bind">
  <input type="hidden" name="username" value="{{ username }}">
  <input type="hidden" name="next" value="{{ next_url }}">
  <button type="submit" class="ghostbtn">没扫过码？重新扫码绑定</button>
  </form>
  {% endif %}
  {% else %}
  <form method="post" action="/login" autocomplete="off">
    <label>用户名<input name="username" autofocus autocomplete="off" value="{{ username }}"></label>
    <label>密码<input name="password" type="password" autocomplete="new-password"
      readonly onfocus="this.removeAttribute('readonly')"
      onmousedown="this.removeAttribute('readonly')"
      placeholder="请手动输入密码"></label>
    <label>验证码
      <span class="caprow">
        <input name="captcha" autocomplete="off" maxlength="4" required placeholder="4 位">
        <img id="capimg" src="/captcha.png?s={{ csid }}" alt="验证码" title="点击换一张"
             onclick="capRefresh()">
        <a class="chg" href="javascript:capRefresh()">换一张</a>
      </span>
    </label>
    <input type="hidden" name="csid" id="csid" value="{{ csid }}">
    <input type="hidden" name="next" value="{{ next_url }}">
    <input type="hidden" name="devfp" id="devfp" value="">
    <button type="submit">登 录</button>
  </form>
  {% endif %}
  {% if dd_enabled %}
  <div class="orr"><span>或</span></div>
  <a class="ddbtn" href="/login/dingtalk{{ ('?next=' + dd_next) if dd_next else '' }}">
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path fill="currentColor"
      d="M12 2a10 10 0 100 20 10 10 0 000-20zm4.3 6.6l-3.1 6.9h2.1l-1.2 4.9-4.6-6.3h2.6l1.3-5.5H9.2l1.4-2.4 5.7 2.4z"/></svg>
    钉钉扫码登录</a>
  <div class="ddsub muted">在钉钉里可直接免登；首次登录会自动与同名平台账号绑定</div>
  {% endif %}
  <div class="hint">为安全起见，密码需手动输入（已禁用浏览器自动填充）；看不清验证码可点击图片换一张。</div>
  <script>
  function capRefresh(){
    var s = (Math.random().toString(16).slice(2) + Math.random().toString(16).slice(2)).slice(0,16);
    document.getElementById('csid').value = s;
    document.getElementById('capimg').src = '/captcha.png?s=' + s + '&t=' + Date.now();
  }
  // ---- 设备指纹：用于识别「同一台电脑」，MFA 信任设备用 ----
  // 只取稳定的硬件/显示特征，不含任何个人信息；配合服务端 UA 指纹合成电脑唯一识别号
  (function(){
    var fp = function(){
      var gl = document.createElement('canvas');
      var d = '';
      try {
        var c = gl.getContext('2d');
        c.textBaseline = 'top'; c.font = '14px Arial';
        c.fillStyle = '#f60'; c.fillRect(0,0,100,20);
        c.fillStyle = '#069'; c.fillText('ITopsFingerprint', 2, 2);
        d = gl.toDataURL();
      } catch(e) { d = 'nocanvas'; }
      return [
        navigator.userAgent, navigator.language, navigator.platform,
        screen.width + 'x' + screen.height, screen.colorDepth,
        (navigator.hardwareConcurrency||0),
        (navigator.deviceMemory||0),
        new Date().getTimezoneOffset(),
        String(d).slice(-160)
      ].join('|');
    };
    // 首次生成后存 localStorage，保证同一浏览器每次一致
    var KEY = 'itops_devfp';
    var v = null;
    try { v = localStorage.getItem(KEY); } catch(e) {}
    if (!v) {
      var raw = fp();
      // FNV-1a 32bit 哈希（够用；服务端再与 UA 指纹组合）
      var h = 2166136261 >>> 0;
      for (var i=0;i<raw.length;i++){ h ^= raw.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0; }
      v = h.toString(16) + '-' + raw.length.toString(16) + '-' +
          (navigator.userAgent||'').length.toString(16);
      try { localStorage.setItem(KEY, v); } catch(e) {}
    }
    var el = document.getElementById('devfp');
    if (el) el.value = v;
  })();
  </script>
</div></body></html>"""


def page(title, body, page_id="", **kw):
    return render_template_string(
        TPL, title=title, body=body, page=page_id, css=CSS,
        platform=conf().get("platform_name", "IT统一运维平台"),
        domains=DOMAIN_CN, user=current_user(), roles=ROLE_CN,
        perms=user_perms(), ai_model=AI_CFG.get("model", "deepseek-v3.2"),
        alert_n=firing_alert_count(), **kw)


def dom_counts():
    rows = cached_rows("domcounts", 15,
                       """SELECT d.domain, s.status, COUNT(*) c FROM device d
                          LEFT JOIN device_status s ON s.device_id=d.id
                          WHERE d.enabled=1 GROUP BY d.domain, s.status""")
    out = {}
    for r in rows:
        d = out.setdefault(r["domain"], {"ok": 0, "warn": 0, "bad": 0, "offline": 0, "unknown": 0, "total": 0})
        st = r["status"] or "unknown"
        if st == "acked":          # 人工确认无异常 → 统计上并入正常
            st = "ok"
        d[st] = d.get(st, 0) + r["c"]
        d["total"] += r["c"]
    return out


# --------------------------------------------------------------------------
# 总览「点数字看设备明细」：弹窗骨架 + 脚本（只在 home 页面出现）
# 说明：所有点击事件都在 JS 里用 addEventListener/onclick 绑定（不用行内 onclick），
#       元素只带 data-* 属性 —— 避免多层引号转义，也更好排查。
# --------------------------------------------------------------------------
DEVICE_MODAL_HTML = (
    "<div class='dvmask' id='dvmask'><div class='dvbox'>"
    "<div class='dvhd'><span id='dvtitle'>📋 设备明细</span>"
    "<span class='x' id='dvclose' title='关闭（Esc）'>✕</span></div>"
    "<div class='dvbar'><span id='dvchips' style='display:flex;gap:6px;flex-wrap:wrap'></span>"
    "<input id='dvkw' placeholder='搜设备名 / IP / 位置，回车筛选'>"
    "<span class='dvsub' id='dvsub'></span></div>"
    "<div class='dvbody' id='dvlist'></div>"
    "</div></div>")

DEVICE_MODAL_JS = r"""
/* 总览设备卡片：点中心数字（该域全部）或图例数字（只看某状态）→ 弹窗列设备明细。
   明细走 /api/domain/devices，状态口径与卡片统计一致（人工确认 acked 并入正常）。 */
(function () {
  var mask = document.getElementById('dvmask');
  if (!mask) { return; }
  var elTitle = document.getElementById('dvtitle');
  var elSub = document.getElementById('dvsub');
  var elChips = document.getElementById('dvchips');
  var elList = document.getElementById('dvlist');
  var elKw = document.getElementById('dvkw');
  var CHIPS = [['', '全部'], ['ok', '正常'], ['warn', '警告'], ['bad', '异常'],
               ['offline', '离线'], ['unknown', '未知']];
  var CLS = { ok: 'ok', warn: 'warn', bad: 'bad', offline: 'off', unknown: 'unk' };
  var curDom = '', curStatus = '', curCounts = {};

  function esc(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function total() {
    var n = 0, k;
    for (k in curCounts) { n += curCounts[k]; }
    return n;
  }
  function chips() {
    elChips.innerHTML = CHIPS.map(function (c) {
      var n = c[0] ? (curCounts[c[0]] || 0) : total();
      var dim = c[0] ? (n === 0 && curStatus !== c[0]) : (total() === 0);
      return '<span class="chip' + (c[0] === curStatus ? ' on' : '') + '" data-s="' + c[0] + '"'
        + (dim ? ' style="opacity:.42"' : '') + '>' + c[1] + ' ' + n + '</span>';
    }).join('');
    Array.prototype.forEach.call(elChips.querySelectorAll('.chip'), function (el) {
      el.onclick = function () { window.dvSetStatus(el.getAttribute('data-s')); };
    });
  }
  function render(d) {
    curCounts = d.counts || {};
    chips();
    elSub.textContent = '当前 ' + d.total + ' 台 ｜ 该域合计 ' + d.all + ' 台'
      + ((elKw && elKw.value) ? '（关键词：' + elKw.value + '）' : '');
    if (!d.items.length) {
      elList.innerHTML = '<div class="empty">没有符合条件的设备</div>';
      return;
    }
    elList.innerHTML = '<table><thead><tr><th style="width:21%">设备</th>'
      + '<th style="width:14%">地址</th><th style="width:12%">位置</th>'
      + '<th style="width:8%">状态</th><th>说明</th>'
      + '<th style="width:15%">最近采集</th></tr></thead><tbody>'
      + d.items.map(function (it) {
          return '<tr class="clickable" data-url="' + it.url + '">'
            + '<td><a href="' + it.url + '">' + esc(it.name) + '</a>'
            + (it.model ? '<div class="muted">' + esc(it.model) + '</div>' : '') + '</td>'
            + '<td class="muted mono">' + esc(it.host || it.code || '-') + '</td>'
            + '<td class="muted">' + esc(it.location || '-') + '</td>'
            + '<td><span class="pill ' + (CLS[it.status] || 'unk') + '">'
            + esc(it.status_cn) + '</span></td>'
            + '<td>' + esc(it.status_text || '-') + '</td>'
            + '<td class="muted">' + esc(it.last_seen || '-') + '</td></tr>';
        }).join('') + '</tbody></table>';
    Array.prototype.forEach.call(elList.querySelectorAll('tr[data-url]'), function (tr) {
      tr.onclick = function () { location.href = tr.getAttribute('data-url'); };
    });
  }
  function load() {
    elList.innerHTML = '<div class="empty">加载中…</div>';
    var url = '/api/domain/devices?dom=' + encodeURIComponent(curDom)
      + '&status=' + encodeURIComponent(curStatus)
      + '&q=' + encodeURIComponent(elKw ? elKw.value : '');
    fetch(url).then(function (r) { return r.json(); }).then(function (d) {
      if (!d || !d.ok) {
        elList.innerHTML = '<div class="empty">' + esc((d && d.message) || '读取失败') + '</div>';
        return;
      }
      elTitle.textContent = '📋 ' + (d.dom_cn || '') + ' 设备明细';
      render(d);
    }).catch(function () {
      elList.innerHTML = '<div class="empty">读取失败（网络或权限问题）</div>';
    });
  }
  window.dvLoad = load;
  window.dvSetStatus = function (s) { curStatus = s || ''; load(); };
  window.dvClose = function () { mask.classList.remove('open'); };
  window.dvOpen = function (dom, status) {
    curDom = dom;
    curStatus = status || '';
    if (elKw) { elKw.value = ''; }
    elTitle.textContent = '📋 设备明细';
    mask.classList.add('open');
    load();
  };
  var x = document.getElementById('dvclose');
  if (x) { x.onclick = window.dvClose; }
  mask.addEventListener('click', function (e) { if (e.target === mask) { window.dvClose(); } });
  if (elKw) {
    elKw.addEventListener('keyup', function (e) {
      if (e.key === 'Enter' || e.keyCode === 13) { load(); }
    });
  }
  /* 饼图中心数字 / 图例数字 → 打开弹窗（data-dom / data-st 由 pie_chart 输出） */
  Array.prototype.forEach.call(document.querySelectorAll('.clic[data-dom]'), function (el) {
    el.onclick = function () {
      window.dvOpen(el.getAttribute('data-dom'), el.getAttribute('data-st') || '');
    };
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' || e.keyCode === 27) { window.dvClose(); }
  });
})();
"""

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.permanent_session_lifetime = timedelta(hours=12)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))

ensure_schema()


@app.before_request
def _guard():
    """统一入口鉴权：登录态 → 接口/图片白名单 → 模块级权限兜底。

    设计原则：默认拒绝。任何新加的页面/接口若落到受保护前缀里，
    即使视图函数忘了加装饰器，也会在这里被拦下。
    """
    g.user = None
    uid = session.get("uid")
    if uid:
        u = q("""SELECT id, username, display_name, role, perms, enabled FROM mon_user
                 WHERE id=%s""", (uid,), one=True)
        if u and u["enabled"]:
            g.user = u
        else:
            session.clear()          # 账号被停用/删除 → 会话立即失效

    path = request.path

    # ---- ① JSON API：要么已登录，要么带合法上报令牌（health 只报存活） ----
    if path.startswith("/api/"):
        if path == "/api/health":
            return None
        if g.user is not None:
            return None
        tok = request.headers.get("X-Token") or ""
        if tok and UPLOAD_TOKEN and secrets.compare_digest(tok, UPLOAD_TOKEN):
            return None              # 采集机 / 展厅巡检侧上报
        return jsonify({"ok": False, "message": "401：未登录或会话已过期"}), 401

    # ---- ② 图片：仅白名单路径可达 ----
    if path.startswith("/img/"):
        if path in IMG_WHITELIST:
            return None
        abort(404)

    # ---- ③ 免登录页面 ----
    if path in PUBLIC_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES):
        return None
    if g.user is None:
        return redirect(url_for("login", next=path))

    # ---- ④ 模块级兜底：页面与写接口都必须有对应权限 ----
    if is_admin():
        return None
    for pref, need in GUARD_RULES:
        if path == pref or path.startswith(pref):
            if need == "admin":
                if request.method == "GET" and not path.startswith("/api/"):
                    flash("该页面仅管理员可用")
                    return redirect(url_for("home"))
                abort(403)
            kind, dom = need
            bad = (kind == "read" and not can_read(dom)) or \
                  (kind == "write" and not can_write(dom))
            if bad:
                if request.method == "GET":
                    flash("该页面需要「%s」的权限，请联系管理员分配" % PERM_CN.get(dom, dom))
                    return redirect(url_for("home"))
                abort(403)
            break
    return None


# --------------------------------------------------------------------------
# 用户操作日志（全站行为埋点）
# --------------------------------------------------------------------------
# 设计：用 before/after_request 钩子自动记录，而不是在每个路由里手写 _audit。
# 好处：新增路由自动纳入审计，不会漏记；坏处：GET 浏览也会产生日志，
#       因此只保留「写操作 + 关键查看」两类，详情页滚动刷新不重复记。
#
# 落库时机放在 after_request（此时 g.user 已在 _guard 里填好，状态码也拿到了）。
# --------------------------------------------------------------------------

def _op_detail_text() -> str:
    """从请求里提取可读的关键参数（不含密码等敏感值）。"""
    try:
        if request.method == "GET":
            args = request.args
        else:
            args = request.form
    except Exception:
        return ""
    parts = []
    for key, val in list(args.items())[:12]:
        # 敏感字段一律不记录：**按关键字匹配**而非固定名单，
        # 否则 confirm / pwd / passwd / api_key 之类的同义字段名会漏出去。
        kl = str(key or "").lower()
        # code 字段有歧义：MFA 验证里是动态码，设备管理里是设备编码。
        # 按路径精确判断，只在验证码相关路径脱敏。
        if kl == "code" and re.match(r"^/mfa/", request.path or ""):
            parts.append("%s=***" % key)
            continue
        if kl in ("k",) or any(w in kl for w in OP_SENSITIVE_WORDS):
            parts.append("%s=***" % key)
            continue
        val = str(val or "").strip()
        if not val:
            continue
        if len(val) > 60:
            val = val[:60] + "…"
        parts.append("%s=%s" % (key, val))
    return " ".join(parts)


@app.before_request
def _op_log_before():
    """埋点开始：记录起始时刻。"""
    g._op_t0 = time.time()
    return None


@app.after_request
def _op_log_after(resp):
    """埋点结束：把本次请求的行为写入 user_op_log。"""
    try:
        path = request.path
        # 静态资源/图片等噪声跳过
        if any(path.startswith(p) for p in OP_SKIP_PATHS):
            return resp
        # 上报接口由采集机调用（无登录用户），不记入「用户操作」
        u = getattr(g, "user", None)
        if u is None:
            return resp
        # 只记录写操作 + 关键页面查看，避免浏览日志淹没真正重要的操作
        method = request.method
        category, action = op_classify(method, path)
        is_write = method != "GET"
        is_key_view = path in ("/", "/alerts", "/users", "/devices", "/config",
                               "/vpn", "/portal", "/nginx", "/dns", "/mac",
                               "/switch", "/exhibition", "/exhibition_log")
        if not (is_write or is_key_view):
            return resp
        ip = (request.headers.get("X-Forwarded-For")
              or request.remote_addr or "-").split(",")[0].strip()
        t0 = getattr(g, "_op_t0", None)
        elapsed = int((time.time() - t0) * 1000) if t0 else 0
        code = resp.status_code
        ok = 1 if code < 400 else 0
        detail = _op_detail_text()
        summary = "%s %s" % (OP_CATEGORY_CN.get(category, category), action)
        ex("""INSERT INTO user_op_log
              (username, display_name, role, ip, method, path, category, action,
               summary, detail, ok, status_code, elapsed_ms)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
           (u.get("username", "")[:64], (u.get("display_name") or "")[:64],
            (u.get("role") or "")[:16], ip[:64], method[:8], path[:190],
            category[:32], action[:64], summary[:500], detail[:4000],
            ok, int(code), elapsed))
    except Exception:                                         # noqa: BLE001
        pass                                                  # 审计失败不能影响业务
    return resp


@app.route("/img/ai-robot.png")
def ai_robot_icon():
    """AI 助手图标（右下角悬浮窗用；无敏感信息，可公开缓存）。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"), "ai-robot.png",
                               max_age=604800)


@app.route("/captcha.png")
def captcha_image():
    """登录验证码图片（不带会话，答案由 sid 派生；图片本身不可缓存）。"""
    sid = _sanitize_sid(request.args.get("s")) or _new_sid()
    png = mon_chart.captcha_png(_captcha_answer(sid))
    resp = app.response_class(png, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ---------------- 日报用图片（钉钉 markdown 里内嵌） ----------------
DAILY_PIE_NOTE = {"exhibition": "数据源：采集机 VNC 巡检上报",
                  "switch": "数据源：SNMP（Prometheus）",
                  "server": "数据源：BMC Redfish"}


def daily_pie_groups():
    counts = dom_counts()
    return [{"title": DOMAIN_CN[d], "counts": counts.get(d, {}),
             "note": DAILY_PIE_NOTE.get(d, "")} for d in DOMAIN_CN]


@app.route("/img/daily-pie.png")
def daily_pie_image():
    """四类设备状态饼图（钉钉日报里内嵌的图片）。

    免登录，但要求 `k` 等于由 secret_key 派生的令牌，避免把数据对外裸奔。
    """
    k = (request.args.get("k") or "").strip()
    if not k or not secrets.compare_digest(k, mon_chart.image_token(SECRET_KEY)):
        abort(403)
    footer = (f"数据时间 {datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ "
              f"{conf().get('platform_name', 'IT统一运维平台')}")
    png = mon_chart.daily_pie_png(daily_pie_groups(), footer=footer)
    resp = app.response_class(png, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-cache, max-age=0"
    return resp


def _next_url(default="/", from_session=True) -> str:
    """解析登录后的跳转目标。

    来源优先级：表单 next 字段 → query next → session 里的 mfa_next/dd_next。

    登录页的表单统一 POST 到 /login（不再回投当前 URL —— 从钉钉回调
    /login/dingtalk/callback 进来的页面回投会撞 405），所以 next 必须
    显式随表单传递，这里做统一收口。

    from_session=False 用于「发起新登录」的场景（如 /login/dingtalk），
    此时不应沿用上一次登录遗留的 session 值。

    只接受站内相对路径，防开放重定向（//evil.com、\\evil.com 一律拒绝）。
    """
    n = (request.form.get("next") or request.args.get("next") or "").strip()
    if not n and from_session:
        n = (session.get("mfa_next") or session.get("dd_next") or "").strip()
    if n.startswith("/") and not n.startswith("//") and "\\" not in n:
        return n
    return default


def _login_page(error="", username="", csid=None, mfa_required=False, mfa_hint="",
                mfa_digits=6, devfp="", mfa_bind=False, mfa_qr="", mfa_secret="",
                mfa_rebind=False):
    nxt = _next_url("")
    return render_template_string(LOGIN_TPL, css=CSS,
                                  platform=conf().get("platform_name", "IT统一运维平台"),
                                  error=error, username=username, dd_enabled=DD_ENABLED,
                                  dd_next=nxt if nxt.startswith("/") else "",
                                  csid=csid or _new_sid(),
                                  mfa_required=mfa_required, mfa_hint=mfa_hint,
                                  mfa_digits=mfa_digits, devfp=devfp,
                                  mfa_bind=mfa_bind, mfa_qr=mfa_qr, mfa_secret=mfa_secret,
                                  mfa_rebind=mfa_rebind, next_url=nxt)


# MFA 信任设备：服务端下发的长期电脑唯一令牌。
# 必须放在 cookie 里（而非前端 localStorage），否则钉钉回调 GET 拿不到 devfp，
# 会同一次登录算出两个设备号，导致「同一台电脑退出再登录还要 MFA」。
DEV_COOKIE = "itops_devid"
DEV_COOKIE_AGE = 365 * 24 * 3600          # 1 年；同一台电脑长期免 MFA


def _dev_cookie_token() -> str:
    """取本次请求的电脑令牌；没有（或格式非法）就现生成一个并标记下发。

    同一请求内缓存在 g 上，保证 _dev_ctx() 被调多次也只生成一个。
    """
    tok = getattr(g, "_devtok", None)
    if tok:
        return tok
    raw = (request.cookies.get(DEV_COOKIE) or "").strip()
    if re.fullmatch(r"[0-9a-f]{32}", raw or ""):
        tok = raw
    else:
        tok = secrets.token_hex(16)
        g._new_devid = tok                  # after_request 负责写回浏览器
    g._devtok = tok
    return tok


@app.after_request
def _set_dev_cookie(resp):
    """首次访问（或 cookie 失效）时下发长期设备令牌。

    SameSite 必须是 **Lax**：钉钉授权完成是从 login.dingtalk.com 顶级导航
    跳回回调地址，Strict 会让这次 GET 不带 cookie，从而又要一次 MFA。
    HttpOnly 防止页面脚本读取/伪造；HTTPS 环境下自动加 Secure。
    """
    # 任何页面响应都确保设备令牌已存在：首次打开登录页时若还没下发，
    # 用户可能直接被带进 MFA 流程，中间跳转/新开标签容易丢设备身份。
    # 已有合法 cookie 的请求只是读出来，不会重复 Set-Cookie。
    skip = globals().get("OP_SKIP_PATHS") or ()
    try:
        if not any(request.path.startswith(p) for p in skip):
            _dev_cookie_token()
    except Exception:                                     # noqa: BLE001
        pass
    tok = getattr(g, "_new_devid", None)
    if tok:
        resp.set_cookie(DEV_COOKIE, tok, max_age=DEV_COOKIE_AGE,
                        httponly=True, samesite="Lax",
                        secure=request.is_secure, path="/")
    return resp


def _dev_ctx():
    """本次请求的设备上下文：前端指纹 + UA 指纹 + **稳定的电脑唯一识别号**。

    device_id 只由服务端设备令牌决定，与 devfp / UA / 是否钉钉回调无关；
    client_fp、ua_fp 仍保留，用于信任设备列表里展示与审计。
    """
    client_fp = (request.form.get("devfp") or request.args.get("devfp") or "").strip()[:64]
    ua = request.headers.get("User-Agent") or ""
    ua_fp = _mfa_mod.ua_fingerprint(ua)
    tok = _dev_cookie_token()
    return {"client_fp": client_fp, "ua": ua, "ua_fp": ua_fp,
            "dev_token": tok,
            "device_id": _mfa_mod.device_id_from_token(tok),
            "ip": (request.headers.get("X-Forwarded-For") or request.remote_addr or "-").split(",")[0].strip()}


def _mfa_enforce_all() -> bool:
    """是否对**所有账号**强制启用 MFA（含新增账号）。

    默认开启：账号首次登录时自动分配 TOTP 密钥并强制扫码绑定，
    避免「新建账号 / 老账号没开 MFA → 钉钉扫码登录直接放行」的绕过。
    紧急回退：conf/config.json 里加 "security": {"mfa_enforce_all": false}。
    """
    try:
        sec = (FILE_CFG.get("security") or {})
        return sec.get("mfa_enforce_all", True) is not False
    except Exception:
        return True


def _mfa_state(u):
    """该用户本次登录是否需要 MFA 验证。返回 (need_mfa, reason, need_bind)。

    need_bind=True 表示：该账号已配置 TOTP 密钥，但**用户本人还没在手机上扫码绑定**。
    这种情况下登录页应先展示二维码让用户扫码，而不是直接要动态验证码
    （否则用户永远拿不到码，登录死锁）。

    **所有账号一律强制 MFA**：若账号还没密钥（新建账号 / 历史未开通），
    这里现场生成密钥并启用 MFA，让用户首次登录先扫码绑定。这样任何新增用户
    都不可能绕过二次验证（钉钉登录与密码登录走的是同一个判定）。
    """
    try:
        _mfa_mod.ensure_tables()
    except Exception:
        return False, "", False

    if _mfa_enforce_all():
        secret = (u.get("mfa_secret") or "").strip()
        if not secret or not int(u.get("mfa_enabled") or 0):
            # 没密钥 → 生成一个；有密钥但被关掉 → 重新启用。
            # 两种情况都保持「未扫码绑定」，下一句会引导到扫码页。
            if not secret:
                secret = _mfa_mod.new_secret()
            ex("UPDATE mon_user SET mfa_secret=%s, mfa_enabled=1, "
               "mfa_user_bound=0, mfa_bound_at=NULL, mfa_last_code='' WHERE id=%s",
               (secret, u["id"]))
            u["mfa_secret"] = secret
            u["mfa_enabled"] = 1
            u["mfa_user_bound"] = 0
            _audit("mfa_auto_enable", u.get("username") or "",
                   "首次登录自动开通 MFA，待本人扫码绑定", True)
    elif not int(u.get("mfa_enabled") or 0) or not (u.get("mfa_secret") or ""):
        return False, "", False

    dev = _dev_ctx()
    bound = _mfa_mod.is_user_bound(u["id"])
    # 信任设备豁免只对「已完成扫码绑定」的用户生效：
    # 未绑定的用户即便有信任设备记录，也要先走扫码绑定。
    if bound and _mfa_mod.is_trusted(u["id"], dev["device_id"]):
        return False, "", False
    if not bound:
        return True, ("首次登录需要先扫码绑定身份验证器，绑定完成后即可使用动态验证码登录"), True
    return True, ("当前电脑不在信任列表（每个账号最多信任 %d 台），请输入身份验证器上的动态验证码"
                  % _mfa_mod.MAX_TRUSTED_DEVICES), False


def _mfa_bind_page(u, uname, dev, error=""):
    """渲染扫码绑定页（二维码 + 手动密钥 + 「我已扫码，下一步」）。

    二维码直接由本账号的 TOTP 密钥生成，扫完即可在 App 里看到动态码。
    """
    secret = (u.get("mfa_secret") or "").strip()
    if not secret:
        # 账号启用了 MFA 但没有密钥（异常状态）：现场生成一个，让用户扫描绑定
        secret = _mfa_mod.new_secret()
        ex("UPDATE mon_user SET mfa_secret=%s, mfa_enabled=1, mfa_bound_at=NOW(), "
           "mfa_user_bound=0, mfa_last_code='' WHERE id=%s", (secret, u["id"]))
        u["mfa_secret"] = secret
    uri = _mfa_mod.otpauth_uri(secret, u["username"],
                               issuer=conf().get("platform_name", "IT统一运维平台"))
    qr = _mfa_mod.qr_code_png_data_uri(uri)
    _audit("mfa_bind_page", u.get("username") or "",
           "展示扫码绑定页（%s）" % u.get("username"), True)
    return _login_page(error, uname, mfa_bind=True, mfa_qr=qr, mfa_secret=secret,
                       mfa_hint="扫码后点击「我已扫码，下一步」即可输入动态验证码。",
                       devfp=dev["client_fp"])


def _finish_login(u, dev=None, nxt="/"):
    """建立登录态：记录/更新信任设备 + 写 session。"""
    dev = dev or _dev_ctx()
    try:
        _mfa_mod.ensure_tables()
        res = _mfa_mod.touch_device(u["id"], u.get("username") or u.get("display_name") or "",
                                    dev["device_id"], dev["client_fp"], dev["ua_fp"],
                                    dev["ua"], dev["ip"])
        if res.get("evicted"):
            _audit("mfa_device_evicted", u.get("username") or "",
                   "超出信任设备上限(%d)，淘汰: %s" % (_mfa_mod.MAX_TRUSTED_DEVICES,
                   "、".join(e.get("label") or "" for e in res["evicted"])), True)
    except Exception as e:                                    # noqa: BLE001
        _audit("mfa_device_record_fail", u.get("username") or "", str(e)[:200], False)
    session.permanent = True
    session["uid"] = u["id"]
    ex("UPDATE mon_user SET last_login=NOW() WHERE id=%s", (u["id"],))
    _audit("login_ok", u.get("username") or "",
           "登录成功（设备=%s%s）" % (dev["device_id"][:12],
                                     "，MFA已验证" if session.get("mfa_verified") else ""), True)
    return redirect(nxt if nxt.startswith("/") else "/")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.remote_addr or "-"
        rec = _login_fail.get(ip)
        if rec and time.time() - rec[1] > 300:
            _login_fail.pop(ip, None)
            rec = None
        if rec and rec[0] >= 8:
            return _login_page("失败次数过多，请 5 分钟后再试", "")
        uname = (request.form.get("username") or "").strip()
        pw = request.form.get("password") or ""
        dev = _dev_ctx()

        # ---------- 第二阶段：密码已通过，正在做 MFA 验证 ----------
        if (request.form.get("mfa_stage") or "") == "1":
            pend = session.get("mfa_pending") or {}
            if not pend.get("uid") or pend.get("at", 0) < time.time() - 300:
                session.pop("mfa_pending", None)
                return _login_page("验证会话已过期，请重新输入密码登录", uname)
            if pend.get("username") != uname:
                session.pop("mfa_pending", None)
                return _login_page("用户名与验证会话不一致，请重新登录", uname)
            code = (request.form.get("mfacode") or "").strip()
            u = q("SELECT * FROM mon_user WHERE id=%s", (pend["uid"],), one=True)
            if not u or not u["enabled"]:
                session.pop("mfa_pending", None)
                return _login_page("账号不存在或已停用", uname)
            ok, msg = _mfa_mod.verify_and_consume(u["id"], u.get("mfa_secret") or "", code)
            if not ok:
                cnt, ts = _login_fail.get(ip, [0, time.time()])
                _login_fail[ip] = [cnt + 1, ts]
                return _login_page(msg, uname, mfa_required=True,
                                   mfa_hint="验证失败，请重新输入身份验证器上的动态码。",
                                   mfa_rebind=not _mfa_mod.is_user_bound(u["id"]),
                                   devfp=dev["client_fp"])
            # 动态码验证通过 → 该用户已在自己手机上完成扫码绑定
            _mfa_mod.mark_user_bound(u["id"])
            _audit("mfa_user_bound", u.get("username") or "",
                   "用户本人扫码绑定完成并通过动态码验证", True)
            session.pop("mfa_pending", None)
            session["mfa_verified"] = True
            _login_fail.pop(ip, None)
            nxt = _next_url("/")
            session.pop("mfa_next", None)
            return _finish_login(u, dev, nxt)

        # ---------- 中间阶段：用户已扫码，切换到「输入动态验证码」 ----------
        if (request.form.get("mfa_stage") or "") in ("bind_next", "bind"):
            pend = session.get("mfa_pending") or {}
            if not pend.get("uid") or pend.get("at", 0) < time.time() - 600:
                session.pop("mfa_pending", None)
                return _login_page("验证会话已过期，请重新输入密码登录", uname)
            if pend.get("username") != uname:
                session.pop("mfa_pending", None)
                return _login_page("用户名与验证会话不一致，请重新登录", uname)
            u = q("SELECT * FROM mon_user WHERE id=%s", (pend["uid"],), one=True)
            if not u or not u["enabled"]:
                session.pop("mfa_pending", None)
                return _login_page("账号不存在或已停用", uname)
            if (request.form.get("mfa_stage") or "") == "bind":
                # 用户主动要求重新扫码 → 回到扫码页
                return _mfa_bind_page(u, uname, dev)
            # bind_next：已扫码 → 进入动态码输入页
            return _login_page("", uname, mfa_required=True,
                               mfa_hint="扫码绑定完成，请输入身份验证器上的 6 位动态验证码。",
                               devfp=dev["client_fp"])

        # ---------- 第一阶段：密码登录 ----------
        ok_cap, cap_msg = captcha_check(request.form.get("csid"),
                                       request.form.get("captcha"))
        if not ok_cap:
            cnt, ts = _login_fail.get(ip, [0, time.time()])
            _login_fail[ip] = [cnt + 1, ts if cnt else time.time()]
            return _login_page(cap_msg, uname, devfp=dev["client_fp"])
        u = q("SELECT * FROM mon_user WHERE username=%s", (uname,), one=True)
        if u and u["enabled"] and check_password_hash(u["password_hash"], pw):
            _login_fail.pop(ip, None)
            need_mfa, hint, need_bind = _mfa_state(u)
            if need_mfa:
                session["mfa_pending"] = {"uid": u["id"], "username": uname, "at": time.time()}
                session["mfa_next"] = _next_url("/")
                if need_bind:
                    # 从未扫码绑定过 → 先展示二维码，绑定后才要动态码
                    return _mfa_bind_page(u, uname, dev)
                return _login_page("", uname, mfa_required=True, mfa_hint=hint,
                                   devfp=dev["client_fp"])
            return _finish_login(u, dev, _next_url("/"))
        cnt, ts = _login_fail.get(ip, [0, time.time()])
        _login_fail[ip] = [cnt + 1, ts if cnt else time.time()]
        return _login_page("用户名或密码错误", uname)
    return _login_page("", "")


@app.route("/login/dingtalk")
def login_dingtalk():
    """跳转到钉钉授权页（浏览器里出二维码，钉钉客户端内直接免登）。"""
    if not DD_ENABLED:
        flash("钉钉登录未启用：请在 conf/config.json 的 dingtalk_login 里填 client_id/client_secret 并置 enabled=true")
        return redirect(url_for("login"))
    state = secrets.token_urlsafe(18)
    nxt = _next_url("/", from_session=False)
    session["dd_state"] = state
    session["dd_next"] = nxt if nxt.startswith("/") else "/"
    return redirect(dd_authorize_url(state))


@app.route("/login/dingtalk/callback", methods=["GET", "POST"])
def login_dingtalk_cb():
    """钉钉回调：校验 state -> 换 code -> 取用户信息 -> 绑定/匹配平台账号 -> 登录。"""
    if not DD_ENABLED:
        return _login_page("钉钉登录未启用")
    if request.method == "POST":
        # 兼容旧缓存页面：登录表单曾回投到当前 URL（此处）。
        # 现在表单统一 POST 到 /login；这里兜底把用户送回登录页重新走一遍，
        # 而不是直接抛 405 Method Not Allowed。
        return redirect(url_for("login"))
    err = (request.args.get("error") or "").strip()
    if err:
        return _login_page("钉钉授权被拒绝或失败：%s" % err)
    code = (request.args.get("code") or "").strip()
    got = (request.args.get("state") or "").strip()
    want = session.pop("dd_state", "")
    if not code or not want or not got or not secrets.compare_digest(got, want):
        return _login_page("登录状态校验失败（state 不匹配），请重新发起钉钉登录")
    try:
        info = dd_userinfo(code)
    except Exception as e:                                     # noqa: BLE001
        return _login_page("调用钉钉接口失败：%s" % str(e)[:200])
    nick = (info.get("nick") or "").strip()
    union = (info.get("unionId") or "").strip()
    openid = (info.get("openId") or "").strip()
    if not union:
        return _login_page("钉钉未返回 unionId，无法完成登录")
    u = q("SELECT * FROM mon_user WHERE dingtalk_unionid=%s", (union,), one=True)
    if not u and DD_LOGIN.get("auto_bind_by_name", True) and nick:
        cands = q("SELECT * FROM mon_user WHERE enabled=1 AND dingtalk_unionid='' AND"
                  " (display_name=%s OR username=%s)", (nick, nick))
        if len(cands) == 1:
            u = cands[0]
            ex("""UPDATE mon_user SET dingtalk_unionid=%s, dingtalk_openid=%s,
                       dingtalk_nick=%s, dingtalk_bound_at=NOW() WHERE id=%s""",
               (union, openid, nick, u["id"]))
            _audit("dingtalk_bind", u["username"], "自动绑定钉钉 %s" % nick, True)
    if not u:
        other = q("SELECT username FROM mon_user WHERE dingtalk_unionid=%s", (union,), one=True)
        if other:
            return _login_page("该钉钉账号已绑定到平台账号「%s」，请用密码登录或联系管理员解绑"
                               % other["username"])
        return _login_page("钉钉账号「%s」还没有对应的平台账号："
                           "请让管理员在「账号管理」新建账号（显示名填成与钉钉昵称一致），"
                           "之后钉钉扫码即可自动绑定" % (nick or "-"))
    if not u["enabled"]:
        return _login_page("平台账号「%s」已停用，请联系管理员" % u["username"])
    # 钉钉登录同样要走 MFA：不在信任设备则要求动态验证码
    dev = _dev_ctx()
    need_mfa, hint, need_bind = _mfa_state(u)
    if need_mfa:
        session["mfa_pending"] = {"uid": u["id"], "username": u["username"], "at": time.time()}
        # 钉钉回调的 URL 上没有 next，真正的目标存在 dd_next 里
        session["mfa_next"] = session.pop("dd_next", "/") or "/"
        if need_bind:
            # 从未扫码绑定过 → 先展示二维码，绑定后才要动态码
            return _mfa_bind_page(u, u["username"], dev)
        return _login_page("", u["username"], mfa_required=True, mfa_hint=hint,
                           devfp=dev["client_fp"])
    _audit("login_dingtalk", u["username"], "钉钉登录 nick=%s" % nick, True)
    return _finish_login(u, dev, session.pop("dd_next", "/") or "/")


@app.route("/mfa/<int:uid>")
@login_required
def mfa_manage(uid):
    """MFA 管理页：绑定/重置 TOTP 密钥、启停 MFA、查看与解绑信任设备。"""
    if not can_write("switch"):
        abort(403)
    _mfa_mod.ensure_tables()
    u = q("SELECT * FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        abort(404)
    me = current_user() and current_user()["id"] == uid
    if not (me or current_user()["role"] == "admin"):
        abort(403)

    secret = (u.get("mfa_secret") or "").strip()
    on = int(u.get("mfa_enabled") or 0) and bool(secret)
    devs = _mfa_mod.trusted_devices(uid)

    # 待显示的新密钥：刚生成且尚未通过动态码验证时（mfa_enabled=0 且 mfa_bound_at 为空）
    pending = (bool(secret) and not int(u.get("mfa_enabled") or 0)
               and not u.get("mfa_bound_at"))
    new_secret = secret if pending else ""
    qr = ""
    if new_secret:
        uri = _mfa_mod.otpauth_uri(new_secret, u["username"],
                                   issuer=conf().get("platform_name", "IT统一运维平台"))
        qr = _mfa_mod.qr_code_png_data_uri(uri)

    dev_rows = ""
    for d in devs:
        dev_rows += (
            "<tr><td>%s</td><td class='mono' style='font-size:11px'>%s</td>"
            "<td class='muted'>%s</td><td class='muted'>%s</td>"
            "<td class='act'><form method='post' action='/mfa/unbind'>"
            "<input type='hidden' name='uid' value='%d'>"
            "<input type='hidden' name='mid' value='%d'>"
            "<button class='btn-sm btn-danger' type='submit'>解绑</button></form></td></tr>"
            % (_e(d.get("device_label") or "-"), _e((d.get("device_id") or "")[:20]),
               _e(str(d.get("last_login") or "-")[:19]), _e(d.get("last_ip") or "-"),
               uid, d["id"]))

    if new_secret:
        bind_box = (
            "<div class='hintbox'><b>① 用身份验证器 App 扫码绑定</b>"
            "<br>钉钉「工作台→更多→安全中心→身份验证器」或 Google Authenticator / Microsoft Authenticator，"
            "选择「添加账号 → 扫描二维码」。"
            "<br><br><b>② 或手动输入密钥</b>（部分 App 不支持扫码）："
            "<code style='font-size:15px;letter-spacing:1px'>%s</code>"
            "<br><br><b>③ 绑定完成后</b>，请在手机上生成 6 位动态码，"
            "<a href='/mfa/%d?verify=1'>点这里验证并启用</a>。"
            "<br><span class='muted'>（不验证不会生效，密钥仅本次显示）</span></div>"
            % (_e(new_secret), uid))
        if qr:
            bind_box = bind_box.replace("<br><b>② 或手动输入密钥</b>",
                                        "<br><img src='%s' style='width:220px;height:220px;background:#fff;"
                                        "padding:8px;border-radius:8px'>"
                                        "<br><b>② 或手动输入密钥</b>" % qr)
        bind_box += ("<br><span class='muted' style='font-size:11px'>标准 otpauth URI：</span>"
                     "<code style='font-size:10px;word-break:break-all'>%s</code>"
                     % _e(_mfa_mod.otpauth_uri(
                         new_secret, u["username"],
                         issuer=conf().get("platform_name", "IT统一运维平台"))))
    elif on:
        bound = int(u.get("mfa_user_bound") or 0)
        bind_box = ("<div class='hintbox'>MFA 已启用。密钥（Base32）："
                    "<code>%s</code><br>"
                    "<span class='muted'>如需更换密钥，点下方「重置密钥」。</span><br>"
                    "<span class='muted'>用户端扫码绑定：</span>%s</div>"
                    % (_e(secret),
                       ("<span class='pill ok'>已扫码绑定</span>" if bound else
                        "<span class='pill warn'>未扫码绑定</span>"
                        "<span class='muted'>（用户下次登录时将先看到二维码，"
                        "扫码绑定后才要求输入动态验证码）</span>")))
    else:
        bind_box = ("<div class='hintbox'>该账号<b>尚未启用 MFA</b>。"
                    "启用后：首次登录需要输入动态验证码；"
                    "登录成功后会记住这台电脑（每账号最多信任 %d 台），"
                    "在信任电脑上再次登录可免验证。</div>" % _mfa_mod.MAX_TRUSTED_DEVICES)

    verify_box = ""
    if request.args.get("verify") and on:
        verify_box = ("<div class='hintbox'><b>请输入手机上显示的 6 位动态验证码</b>"
                      "<form method='post' action='/mfa/verify'>"
                      "<input type='hidden' name='uid' value='%d'>"
                      "<input name='code' maxlength='6' pattern='[0-9]*' inputmode='numeric' "
                      "style='width:120px;letter-spacing:4px;font-size:17px;text-align:center' required>"
                      "<button class='btn' type='submit'>验证并启用</button></form></div>" % uid)

    body = ("<h2>MFA 多因子认证 · %s</h2>"
            "<p><a class='btn-sm' href='/users'>← 返回账号管理</a></p>"
            "<div class='card'><div class='sub'>当前状态</div>"
            "<p>%s</p>%s%s</div>"
            "<div class='card'><div class='sub'>操作</div>"
            "<form method='post' action='/mfa/%s/gen' style='display:inline'>"
            "<button class='btn' type='submit'>%s</button></form> "
            "<form method='post' action='/mfa/%s/toggle' style='display:inline' "
            'onsubmit="return confirm(\'确认%s？\')">'
            "<button class='btn %s' type='submit'>%s</button></form></div>"
            "<div class='card'><div class='sub'>信任设备（最多 %d 台，免 MFA 登录）</div>"
            "<table><thead><tr><th style='width:26%%'>设备</th><th>电脑唯一识别号</th>"
            "<th style='width:18%%'>最后登录</th><th style='width:14%%'>IP</th>"
            "<th style='width:8%%'>操作</th></tr></thead><tbody>%s</tbody></table></div>"
            % (_e(u["username"]),
               ("<span class='pill ok'>🔐 已启用</span>" if on else "<span class='pill unk'>未启用</span>"),
               bind_box, verify_box,
               uid, ("重置密钥" if on else "生成密钥并绑定"),
               uid, ("关闭 MFA" if on else "启用 MFA"),
               ("btn-danger" if on else ""), ("关闭 MFA" if on else "启用 MFA"),
               _mfa_mod.MAX_TRUSTED_DEVICES,
               dev_rows or "<tr><td colspan=5 class='muted'>暂无信任设备</td></tr>"))
    return page("MFA 管理", body, "users")


@app.route("/mfa/<int:uid>/gen", methods=["POST"])
@login_required
def mfa_gen(uid):
    """生成（或重置）TOTP 密钥，放 session 待页面显示并由用户验证后启用。"""
    if not can_write("switch"):
        abort(403)
    u = q("SELECT * FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        abort(404)
    _mfa_mod.ensure_tables()
    secret = _mfa_mod.new_secret()
    # 先不启用，等用户在页面上输入动态码验证通过后再启用
    # 新密钥必须重新扫码 → 清除「本人已绑定」标记
    ex("UPDATE mon_user SET mfa_secret=%s, mfa_enabled=0, mfa_bound_at=NULL, "
       "mfa_user_bound=0, mfa_last_code='' WHERE id=%s", (secret, uid))
    _audit("mfa_secret_gen", u["username"], "生成新的 TOTP 密钥（待验证）", True)
    flash("密钥已生成，请用身份验证器 App 扫码或手动输入密钥，然后输入动态码完成绑定")
    return redirect("/mfa/%d?verify=1" % uid)


@app.route("/mfa/<int:uid>/verify", methods=["POST"])
@login_required
def mfa_verify(uid):
    """用动态码验证密钥，验证通过才真正启用 MFA。"""
    if not can_write("switch"):
        abort(403)
    u = q("SELECT * FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        abort(404)
    secret = (u.get("mfa_secret") or "").strip()
    if not secret:
        flash("尚未生成密钥", "error")
        return redirect("/mfa/%d" % uid)
    code = (request.form.get("code") or "").strip()
    ok, msg = _mfa_mod.verify_and_consume(uid, secret, code)
    if not ok:
        _audit("mfa_bind_fail", u["username"], msg[:200], False)
        flash("绑定失败：%s" % msg, "error")
        return redirect("/mfa/%d?verify=1" % uid)
    _mfa_mod.enable_mfa(uid, secret)
    # 管理员是用「用户手机上的动态码」验证的 → 等价于用户已完成扫码绑定
    _mfa_mod.mark_user_bound(uid)
    _audit("mfa_enabled", u["username"], "MFA 绑定成功并启用", True)
    flash("MFA 已启用。下次登录若不在信任电脑上，将要求输入动态验证码")
    return redirect("/mfa/%d" % uid)


@app.route("/mfa/<int:uid>/toggle", methods=["POST"])
@login_required
def mfa_toggle(uid):
    """启用/关闭 MFA。关闭会清空密钥与信任设备。"""
    if not can_write("switch"):
        abort(403)
    u = q("SELECT * FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        abort(404)
    _mfa_mod.ensure_tables()
    on = int(u.get("mfa_enabled") or 0) and bool(u.get("mfa_secret"))
    if on:
        _mfa_mod.disable_mfa(uid)
        _audit("mfa_disabled", u["username"], "关闭 MFA（清空密钥与信任设备）", True)
        flash("已关闭 %s 的 MFA" % u["username"])
    else:
        secret = (u.get("mfa_secret") or "").strip() or _mfa_mod.new_secret()
        ex("UPDATE mon_user SET mfa_secret=%s, mfa_enabled=0, mfa_bound_at=NULL, "
           "mfa_user_bound=0, mfa_last_code='' WHERE id=%s", (secret, uid))
        _audit("mfa_enable_pending", u["username"], "开启 MFA 流程，待用户扫码验证", True)
        flash("请用身份验证器 App 扫码绑定，然后输入动态码完成启用")
        return redirect("/mfa/%d?verify=1" % uid)
    return redirect("/mfa/%d" % uid)


@app.route("/mfa/unbind", methods=["POST"])
@login_required
def mfa_unbind():
    """解绑一台信任设备（该电脑下次登录需重新 MFA）。"""
    if not can_write("switch"):
        abort(403)
    uid = int(request.form.get("uid") or 0)
    mid = int(request.form.get("mid") or 0)
    u = q("SELECT username FROM mon_user WHERE id=%s", (uid,), one=True)
    if u:
        _mfa_mod.unbind_device(uid, mid)
        _audit("mfa_device_unbind", u["username"], "解绑信任设备 #%d" % mid, True)
        flash("已解绑该设备，该电脑下次登录需重新验证")
    return redirect("/mfa/%d" % uid)


@app.route("/users/dd_unbind", methods=["POST"])
@admin_required
def users_dd_unbind():
    """管理员解绑某账号的钉钉绑定。"""
    uid = request.form.get("id") or (request.get_json(silent=True) or {}).get("id")
    u = q("SELECT username FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        flash("账号不存在")
        return redirect(url_for("users_view"))
    ex("""UPDATE mon_user SET dingtalk_unionid='', dingtalk_openid='', dingtalk_nick='',
               dingtalk_bound_at=NULL WHERE id=%s""", (uid,))
    _audit("dingtalk_unbind", u["username"], "管理员解绑", True)
    flash("已解绑「%s」的钉钉账号；该用户下次钉钉扫码会重新绑定" % u["username"])
    return redirect(url_for("users_view"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def home():
    counts = dom_counts()
    # ---------- 四类设备状态的饼状图 ----------
    pies = []
    for dom, cn in DOMAIN_CN.items():
        if not can_read(dom):
            continue          # 无该域任何权限：总览上不显示该类卡片
        c = counts.get(dom, {})
        vals = {k: c.get(k, 0) for k in PIE_ORDER}
        total = sum(vals.values())
        bad = vals["bad"] + vals["offline"]
        cls = "bad" if bad else ("warn" if vals["warn"] else "")
        # 数据源说明 + 故障合计行（仿参考卡片的「故障设备」）
        foot = (f"<div class='piefoot bad'>⚠️ 故障设备 <b>{bad}</b> 台（异常 {vals['bad']}"
                f" · 离线 {vals['offline']}）</div>" if bad
                else "<div class='piefoot ok'>✅ 无故障设备</div>")
        pies.append(f"""<div class="piecard {cls}">
          <div class="pchd">{DOMAIN_ICON[dom]} {cn}
            <span class="tip">点数字看设备明细</span>
            <a href="/domain/{dom}">查看详情 →</a></div>
          {pie_chart(vals, dom=dom)}
          {foot}
          <div class="muted" style="margin-top:6px">{DOMAIN_SRC.get(dom,'')}</div>
        </div>""")

    # ---------- 最新告警（可点进设备详情） ----------
    alerts = q("""SELECT a.*, d.name dev_name, d.id dev_id, d.code dev_code, d.host dev_host
                  FROM alert_event a LEFT JOIN device d ON d.id=a.device_id
                  ORDER BY a.started_at DESC LIMIT 20""")

    def _arow(a):
        dm = DOMAIN_CN.get(a["domain"], a["domain"])
        if a["dev_id"]:
            dev = (f"<a href='/device/{a['dev_id']}'>{_e(a['dev_name'])}</a>"
                   f"<div class='muted'>{_e(a['dev_host']) or _e(a['dev_code']) or ''}</div>")
            act = f"<a href='/device/{a['dev_id']}'>设备详情 →</a>"
        else:
            dev, act = f"{_e(a['dev_name']) or '-'}", "<span class='muted'>-</span>"
        lvl = "bad" if a["level"] == "critical" else "warn"
        st = "bad" if a["status"] == "firing" else "ok"
        st_cn = "未恢复" if a["status"] == "firing" else ("已确认" if a["status"] == "acked" else "已恢复")
        det = (a["detail"] or "").strip().replace("\n", " ")
        det_html = f"<div class='muted'>{_e(det[:120])}</div>" if det else ""
        return (f"<tr class='clickable'><td>{a['started_at']:%m-%d %H:%M}</td>"
                f"<td>{dm}</td><td>{dev}</td>"
                f"<td><span class='pill {lvl}'>{_e(a['level'])}</span></td>"
                f"<td>{_e(a['title'])}{det_html}</td>"
                f"<td><span class='pill {st}'>{st_cn}</span></td>"
                f"<td>{act}</td></tr>")

    arows = "".join(_arow(a) for a in alerts) or \
        "<tr><td colspan=7 class='muted'>近 7 天无告警</td></tr>"

    runs = q("""SELECT source, MAX(finished_at) last_at, SUM(ok) okn, COUNT(*) n
                FROM collect_run WHERE started_at >= NOW() - INTERVAL 1 DAY GROUP BY source""")
    rrow = "".join(f"<tr><td>{_e(r['source'])}</td><td>{r['last_at']}</td>"
                   f"<td>{r['okn']}/{r['n']}</td></tr>" for r in runs) or \
        "<tr><td colspan=3 class='muted'>近 24h 无采集记录</td></tr>"

    shots = q(f"""SELECT * FROM screenshot WHERE captured_at >= NOW() - INTERVAL {retention_days()} DAY
                  ORDER BY captured_at DESC LIMIT 4""")
    scards = "".join(
        f"<div class='shot'><a href='/shots/{s['rel_path']}' target='_blank'>"
        f"<img src='/shots/{s['rel_path']}' loading='lazy'></a>"
        f"<div class='cap'>{s['captured_at']:%m-%d %H:%M} · {DOMAIN_CN.get(s['domain'], s['domain'])}"
        f"</div></div>" for s in shots) or "<div class='empty'>暂无截图</div>"

    body = f"""<h2>设备状态总览（按类型）</h2>
    <div class="pies">{''.join(pies) or
        "<div class='card muted'>当前账号没有可管理的设备域（如需权限请联系管理员在「账号管理」分配）。</div>"}</div>
    <h2>最新告警</h2>
    <table><thead><tr><th>时间</th><th>类别</th><th>对象</th><th>级别</th><th>告警</th>
      <th>状态</th><th></th></tr></thead><tbody>{arows}</tbody></table>
    <div class="grid2">
      <div><h2>采集健康（近 24h）</h2>
        <table><thead><tr><th>数据源</th><th>最近一次</th><th>成功/轮次</th></tr></thead>
        <tbody>{rrow}</tbody></table></div>
      <div><h2>最新截图 <a class="btn-sm" href="/shots">截图库 →</a></h2>
        <div class="shots">{scards}</div></div>
    </div>
    {DEVICE_MODAL_HTML}
    <script>{DEVICE_MODAL_JS}</script>"""
    return page("总览", body, "home")


# 注意：conf() 读的是数据库 app_config 表；config.json 里的基础设施/密钥类配置走 FILE_CFG
DD_LOGIN = (FILE_CFG.get("dingtalk_login") or {})
DD_ENABLED = bool(DD_LOGIN.get("enabled") and DD_LOGIN.get("client_id")
                  and DD_LOGIN.get("client_secret"))


def dd_authorize_url(state, next_path="/") -> str:
    """钉钉 OAuth2 授权地址（浏览器里呈现二维码；钉钉客户端内则直接免登）。"""
    params = {
        "redirect_uri": DD_LOGIN.get("redirect_uri", ""),
        "response_type": "code",
        "client_id": DD_LOGIN.get("client_id", ""),
        "scope": "openid",
        "state": state,
        "prompt": "consent",
    }
    return "https://login.dingtalk.com/oauth2/auth?" + urllib.parse.urlencode(params)


def _dd_http(url, payload=None, token=None, timeout=15):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-acs-dingtalk-access-token"] = token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def dd_userinfo(code) -> dict:
    """code -> 钉钉用户信息 {nick, unionId, openId, avatarUrl}。失败抛异常。"""
    tk = _dd_http("https://api.dingtalk.com/v1.0/oauth2/userAccessToken", {
        "clientId": DD_LOGIN.get("client_id", ""),
        "clientSecret": DD_LOGIN.get("client_secret", ""),
        "code": code, "grantType": "authorization_code"})
    at = tk.get("accessToken")
    if not at:
        raise RuntimeError("未取到 userAccessToken（检查 client_id/secret）")
    return _dd_http("https://api.dingtalk.com/v1.0/contact/users/me", token=at)


def mac_key(raw) -> str:
    """任意 MAC 写法 -> 12 位小写十六进制（查登记表用）。不合格返回空串。"""
    h = re.sub(r"[^0-9a-fA-F]", "", str(raw or "")).lower()
    return h if len(h) == 12 else ""


def sw_cell(r) -> str:
    """TOP 表「接入交换机 / 接入点」单元格（端口 / VLAN / 无线 AP）。"""
    vlan = (" · VLAN %s" % _e(str(r.get("sw_vlan")))) if r.get("sw_vlan") else ""
    if r.get("wifi"):
        return ("<b>%s</b> <span class='pill ok'>无线接入</span>"
                "<div class='muted' style='font-size:11px'>经 %s 无线控制器%s</div>"
                % (_e(r.get("ap") or "-"), _e(r.get("sw_code") or "-"), vlan))
    loc = (" <span class='muted' style='font-size:11px'>📍%s</span>" % _e(r["sw_loc"])
           if r.get("sw_loc") else "")
    if not r.get("sw"):
        return ("<span class='pill unk'>未定位</span>"
                "<div class='muted' style='font-size:11.5px'>不在交换机 MAC 表中"
                "（虚拟机 / 未纳管设备？）</div>")
    label, role = _e(r["sw"]), _e(r.get("sw_role") or "")
    code = _e(r.get("sw_code") or "")
    extra = ""
    if r.get("sw_multi"):
        extra += ("<span class='pill warn' title='该 MAC 同时出现在多台交换机的末端口'>多端口</span>")
    if r.get("sw_uplink"):
        peer = _e(r.get("sw_peer") or "")
        extra += ("<span class='pill warn' title='该 MAC 没有落在任何末端口，而是经上联口学到%s'>"
                  "上联口</span>" % (("（对端 %s）" % peer) if peer else ""))
    if r.get("sw_uplink") and not r.get("sw_multi"):
        line2 = "%s%s%s" % (_e(r.get("sw_port") or "-"), vlan,
                            (" → %s" % _e(r.get("sw_peer"))) if r.get("sw_peer") else "")
        tip = ("%s · %s" % (code, role)).strip(" ·")
        return ("<b>%s</b> <span class='muted' style='font-size:11px'>%s</span>%s%s"
                "<div class='muted mono' style='font-size:11px' title='%s'>%s</div>"
                % (label, role, loc, extra, tip, line2))
    tip = ("%s · %s" % (code, role)).strip(" ·")
    return ("<b>%s</b> <span class='muted' style='font-size:11px'>%s</span>%s%s"
            "<div class='muted mono' style='font-size:11px' title='%s'>%s%s</div>"
            % (label, role, loc, extra, tip, _e(r.get("sw_port") or "-"), vlan))


def mac_registry_map() -> dict:
    """{归一化 MAC: 登记记录}（2 分钟缓存）。"""
    try:
        rows = cached_rows("macreg", 120,
                           "SELECT mac, mac_fmt, name, names, dept, post, dev_type,"
                           " region, vlan, conflict FROM mac_registry", None, ("device",))
        return {r["mac"]: r for r in (rows or []) if r.get("mac")}
    except Exception:
        return {}


def firing_alert_count() -> int:
    """当前未恢复告警数（导航角标；20 秒缓存）。"""
    try:
        rows = cached_rows("alertn", 20,
                           "SELECT COUNT(*) c FROM alert_event WHERE status='firing'",
                           None, ("device",))
        return int((rows[0] or {}).get("c") or 0) if rows else 0
    except Exception:
        return 0


def _name_cell(d, editable=False) -> str:
    """名称单元格：可编辑时带铅笔按钮（行内改成输入框）。"""
    html = f"<span class='nmval'>{_e(d['name'])}</span>"
    if not d.get("enabled"):
        html += "<span class=tag>已停用</span>"
    if editable:
        html += (" <a class='nm-edit' href='javascript:void(0)' data-name=\"%s\" "
                 "onclick=\"nmEdit(%d, this)\" title='修改名称'>✏️</a>"
                 % (_e(d["name"]), d["id"]))
    return html


# 告警中心：确认（人工处理）与联动机器人通知
VLAN_JS = r"""
/* ==================== VLAN 3D 关系图 ====================
   数据（mon_vlan.graph()）：
     switches     : 交换机（reach_ok 可达性 / role 角色 / level 层级 / access 下挂终端 / has_vlan）
     vlans        : VLAN（承载它的交换机、网关、端口数）
     switch_edges : VLAN ↔ 交换机（承载关系）
     route_edges  : VLAN ↔ 三层接口设备（该设备是这个 VLAN 的网关）
     pair_edges   : VLAN ↔ VLAN（同一台设备同时做两个 VLAN 的网关 → 之间可路由）
     switch_links : 交换机 ↔ 交换机（LLDP 实测链路 + 双向互测结果 + 端口）

   三组交互（2026-09-22 新增）：
     ① 图例开关：点图例项 → 显示/隐藏该图层（交换机可达/连不通、承载线、三层网关、VLAN 互访）
     ② 只看某个 VLAN：只留它的圆盘 + 承载它的交换机 + 它的网关/互访线，镜头拉近
     ③ 只看某台交换机的上下层：按角色层级判断上联/下联/平级，画出链路并列出端口与时延
   ==================================================== */
(function () {
  var box = document.getElementById('c3d');
  if (!box || typeof THREE === 'undefined') { return; }
  var DATA = window.VLAN_DATA || { vlans: [], switches: [], switch_edges: [],
                                   route_edges: [], pair_edges: [], switch_links: [] };
  var vlans = DATA.vlans || [], switches = DATA.switches || [];
  var switchEdges = DATA.switch_edges || [], routeEdges = DATA.route_edges || [];
  var pairEdges = DATA.pair_edges || [], swLinks = DATA.switch_links || [];

  var W = function () { return box.clientWidth || 960; };
  var H = function () { return Math.max(520, Math.min(820, window.innerHeight - 230)); };

  var scene = new THREE.Scene();
  scene.background = new THREE.Color(0x061425);
  scene.fog = new THREE.FogExp2(0x061425, 0.0032);
  var camera = new THREE.PerspectiveCamera(46, W() / H(), 0.5, 2000);
  camera.position.set(0, 58, 82);
  var renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setSize(W(), H());
  box.appendChild(renderer.domElement);
  var controls = new THREE.OrbitControls(camera, renderer.domElement);
  var RINGS = window.VLAN_RINGS || 1;
  controls.enableDamping = true; controls.dampingFactor = 0.08;
  controls.target.set(0, 14, 0);
  controls.autoRotate = true; controls.autoRotateSpeed = 0.5;
  controls.minDistance = 18; controls.maxDistance = 340;

  scene.add(new THREE.AmbientLight(0x8fb7d9, 0.75));
  var d1 = new THREE.DirectionalLight(0xffffff, 0.75); d1.position.set(60, 90, 50); scene.add(d1);
  var d2 = new THREE.DirectionalLight(0x39c6ff, 0.35); d2.position.set(-70, 40, -60); scene.add(d2);

  var grid = new THREE.GridHelper(320, 64, 0x2a5f96, 0x123456);
  grid.position.y = -0.2; scene.add(grid);

  /* ---------- 颜色 ---------- */
  var NET_OK = 0x22c55e, NET_BAD = 0xff3b3b, NET_UNK = 0x94a3b8;
  var L3_COLOR = 0x2f9bff, PAIR_COLOR = 0xffd166;
  var UP_COLOR = 0xff9f43, DOWN_COLOR = 0x2dd4bf, PEER_COLOR = 0x94a3b8;
  var PALETTE = [0x38bdf8, 0x2dd4bf, 0xa78bfa, 0xf472b6, 0xffa23e, 0x818cf8,
                 0x4ade80, 0xfb7185, 0x22d3ee, 0xfacc15, 0xc084fc, 0x34d399];
  function vlanColor(id) { return PALETTE[Math.abs(parseInt(id, 10)) % PALETTE.length]; }
  function netColorOf(sw) {
    if (sw.reach_ok === 1) { return NET_OK; }
    if (sw.reach_ok === 0) { return NET_BAD; }
    return NET_UNK;
  }
  function mat(color, glow) {
    return new THREE.MeshStandardMaterial({
      color: color, metalness: 0.5, roughness: 0.36,
      emissive: new THREE.Color(color).multiplyScalar(glow === undefined ? 0.35 : glow) });
  }

  /* ---------- 文字标签（Sprite） ---------- */
  function label(text, color, scale) {
    var pad = 10, fs = 34;
    var cv = document.createElement('canvas'), ctx = cv.getContext('2d');
    var font = '600 ' + fs + 'px "Microsoft YaHei","PingFang SC",sans-serif';
    ctx.font = font;
    cv.width = Math.ceil(ctx.measureText(text).width) + pad * 2;
    cv.height = fs + pad * 2;
    ctx = cv.getContext('2d');
    ctx.font = font;
    ctx.fillStyle = 'rgba(6,21,41,.8)';
    ctx.strokeStyle = 'rgba(65,190,255,.55)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(pad, 1); ctx.lineTo(cv.width - pad, 1); ctx.lineTo(cv.width - pad, cv.height - 1);
    ctx.lineTo(pad, cv.height - 1); ctx.closePath();
    ctx.fill(); ctx.stroke();
    ctx.fillStyle = '#' + ('000000' + color.toString(16)).slice(-6);
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText(text, cv.width / 2, cv.height / 2 + 1);
    var tex = new THREE.CanvasTexture(cv);
    tex.minFilter = THREE.LinearFilter;
    var sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true,
      depthTest: false, depthWrite: false }));
    var k = scale || 1;
    sp.scale.set(4.2 * k * (cv.width / cv.height), 4.2 * k, 1);
    sp.renderOrder = 30;
    return sp;
  }

  /* ---------- 交换机：立体机箱 ---------- */
  function switchMesh(sw) {
    var c = netColorOf(sw);
    var g = new THREE.Group();
    var ch = new THREE.Mesh(new THREE.BoxGeometry(5.6, 1.3, 3.2), mat(c, 0.3));
    ch.add(new THREE.LineSegments(new THREE.EdgesGeometry(ch.geometry),
      new THREE.LineBasicMaterial({ color: 0x08182a, transparent: true, opacity: 0.8 })));
    g.add(ch);
    var step = 0.35, x0 = -(11 * step) / 2;
    for (var i = 0; i < 11; i++) {
      var p = new THREE.Mesh(new THREE.BoxGeometry(0.26, 0.3, 0.2), mat(c, 0.5));
      p.position.set(x0 + i * step, -0.12, 1.72);
      g.add(p);
    }
    for (var k = 0; k < 4; k++) {
      var led = new THREE.Mesh(new THREE.SphereGeometry(0.15, 8, 8), mat(c, 1.2));
      led.position.set(-2.4 + k * 0.45, 0.36, 1.72);
      g.add(led);
    }
    return g;
  }

  /* ---------- 布局：外圈交换机 / 内圈 VLAN ---------- */
  var R_SW = 36, R_VL_BASE = 15, R_VL_STEP = 13, PER_RING = 12, Y_VL = 14;
  var swPos = {}, vlanPos = {}, swMesh = {}, vlanMesh = {};
  var swLabels = {}, vlanLabels = {}, pickables = [], labels = [];
  var swById = {};
  switches.forEach(function (sw) { swById[sw.ip] = sw; });

  switches.forEach(function (sw, i) {
    var a = (i / Math.max(1, switches.length)) * Math.PI * 2;
    var x = Math.cos(a) * R_SW, z = Math.sin(a) * R_SW;
    swPos[sw.ip] = new THREE.Vector3(x, 1.6, z);
    var g = switchMesh(sw);
    g.position.set(x, 0.9, z);
    g.userData = { kind: 'sw', ip: sw.ip, rec: sw };
    g.traverse(function (o) { o.userData = g.userData; if (o.isMesh) { pickables.push(o); } });
    scene.add(g);
    swMesh[sw.ip] = g;
    var nm = (sw.name || sw.ip).trim();
    if (nm.length > 14) { nm = nm.slice(0, 13) + '…'; }
    var lb = label(nm + (sw.reach_ok === 0 ? ' (不通)' : ''), netColorOf(sw), 0.5);
    lb.position.set(x, 4.6, z);
    scene.add(lb); labels.push(lb);
    swLabels[sw.ip] = lb;
  });

  /* VLAN 数量多时（实测核心 1 台就带 27 个 VLAN，全网 34 个），单圈会挤成一团：
     每 12 个排一层环、逐层抬高；盘径随数量自适应；标签只留 "VLAN <id>"（网关看详情面板）。 */
  var nV = Math.max(1, vlans.length);
  var discR = Math.max(1.15, Math.min(3.0, 7.5 / Math.sqrt(nV) + 0.75));
  var rings = Math.ceil(nV / PER_RING);
  vlans.forEach(function (v, i) {
    var ring = Math.floor(i / PER_RING);
    var inRing = Math.min(PER_RING, nV - ring * PER_RING);
    var idx = i - ring * PER_RING;
    var R = R_VL_BASE + ring * R_VL_STEP;
    var a = (idx / Math.max(1, inRing)) * Math.PI * 2 - Math.PI / 2
      + ring * (Math.PI / PER_RING);
    var y = Y_VL + ring * 7;
    var x = Math.cos(a) * R, z = Math.sin(a) * R;
    vlanPos[v.id] = new THREE.Vector3(x, y, z);
    var col = vlanColor(v.id);
    var disc = new THREE.Mesh(new THREE.CylinderGeometry(discR, discR, 1.0, 26), mat(col, 0.42));
    disc.position.set(x, y, z);
    var halo = new THREE.Mesh(new THREE.TorusGeometry(discR + 0.4, 0.11, 8, 30), mat(col, 0.9));
    halo.rotation.x = Math.PI / 2; halo.position.set(x, y, z);
    var gg = new THREE.Group();
    gg.add(disc); gg.add(halo);
    gg.userData = { kind: 'vlan', id: v.id, rec: v };
    gg.traverse(function (o) { o.userData = gg.userData; if (o.isMesh) { pickables.push(o); } });
    scene.add(gg);
    vlanMesh[v.id] = gg;
    var txt = 'VLAN ' + v.id + (v.gateway_ip ? ' · ' + v.gateway_ip : '');
    var lb = label(txt, col, 0.42);
    lb.position.set(x, y + discR + 1.5, z);
    scene.add(lb); labels.push(lb);
    vlanLabels[v.id] = lb;
  });

  /* ---------- 取景自适应：放在布局之后！
     注意 R_SW / R_VL_BASE 是「布局」段才声明的 var —— 在上面提前用会因变量提升拿到
     undefined，算出 NaN 相机位置，画面直接全黑（已踩过）。 ---------- */
  function fitAll() {
    var maxR = Math.max(R_SW, R_VL_BASE + (Math.max(1, rings) - 1) * R_VL_STEP) + 6;
    var camDist = maxR * 3.3;                 // 拉远一点：近端设备（离相机最近那侧）不会被下边缘裁掉
    camera.position.set(0, camDist * 0.7, camDist * 0.9);
    controls.target.set(0, 10 + rings * 3, 0);
    controls.update();
  }
  fitAll();

  /* 镜头对准某个点（从圆心朝外的方向拉开，带一点俯角） */
  function fitTo(p, dist) {
    var out = new THREE.Vector3(p.x, 0, p.z);
    if (out.length() < 0.01) { out.set(0, 0, 1); }
    out.normalize().multiplyScalar(dist || 34);
    camera.position.set(p.x + out.x, p.y + 20, p.z + out.z);
    controls.target.set(p.x, p.y, p.z);
    controls.update();
  }

  /* ---------- 边：承载 / 三层 / VLAN 间可路由 ---------- */
  function edgeLine(p1, p2, color, opacity, radius, isTube) {
    if (isTube) {
      var curve = new THREE.CatmullRomCurve3([p1, p1.clone().lerp(p2, 0.5), p2]);
      var m = new THREE.Mesh(new THREE.TubeGeometry(curve, 18, radius || 0.14, 8, false),
        mat(color, 0.6));
      m.material.transparent = true; m.material.opacity = opacity;
      scene.add(m);
      return m;
    }
    var geo = new THREE.BufferGeometry().setFromPoints([p1, p2]);
    var ln = new THREE.Line(geo, new THREE.LineBasicMaterial(
      { color: color, transparent: true, opacity: opacity }));
    scene.add(ln);
    return ln;
  }

  var carrierMeshes = [];
  switchEdges.forEach(function (e) {
    var p1 = swPos[e.host], p2 = vlanPos[e.vlan];
    if (!p1 || !p2) { return; }
    var col = swById[e.host] ? netColorOf(swById[e.host]) : NET_UNK;
    var a = p1.clone(); a.y = 2.0;
    var b = p2.clone(); b.y = p2.y - 1.2;
    var m = edgeLine(a, b, col, 0.32, 0.06, false);
    m.userData = { kind: 'carrier', vlan: e.vlan, host: e.host };
    carrierMeshes.push(m);
  });

  var routeMeshes = [];
  routeEdges.forEach(function (e) {
    var p1 = swPos[e.host], p2 = vlanPos[e.vlan];
    if (!p1 || !p2) { return; }
    var a = p1.clone(); a.y = 2.6;
    var b = p2.clone(); b.y = p2.y;
    var m = edgeLine(a, b, L3_COLOR, 0.92, 0.15, true);
    m.userData = { kind: 'route', vlan: e.vlan, host: e.host, ip: e.ip };
    routeMeshes.push(m);
  });

  var pairMeshes = [];
  pairEdges.forEach(function (e) {
    var p1 = vlanPos[e.a], p2 = vlanPos[e.b];
    if (!p1 || !p2) { return; }
    var a = p1.clone(); a.y = p1.y + 1.5;
    var b = p2.clone(); b.y = p2.y + 1.5;
    var mid = a.clone().lerp(b, 0.5); mid.y += 8;
    var curve = new THREE.QuadraticBezierCurve3(a, mid, b);
    var m = new THREE.Mesh(new THREE.TubeGeometry(curve, 20, 0.1, 8, false), mat(PAIR_COLOR, 0.6));
    m.material.transparent = true; m.material.opacity = 0.55;
    m.userData = { kind: 'pair', a: e.a, b: e.b, host: e.host };
    scene.add(m);
    pairMeshes.push(m);
  });

  /* ---------- 交换机之间的链路（只在「只看某台交换机」时显示，按上/下/平级着色） ---------- */
  var linkMeshes = [];
  swLinks.forEach(function (l) {
    var p1 = swPos[l.a], p2 = swPos[l.b];
    if (!p1 || !p2) { return; }
    var a = p1.clone(); a.y = 2.4;
    var b = p2.clone(); b.y = 2.4;
    var mid = a.clone().lerp(b, 0.5); mid.y += 5;
    var curve = new THREE.QuadraticBezierCurve3(a, mid, b);
    var m = new THREE.Mesh(new THREE.TubeGeometry(curve, 16, 0.16, 8, false),
      mat(PEER_COLOR, 0.7));
    m.material.transparent = true; m.material.opacity = 0.95;
    m.userData = { kind: 'link', a: l.a, b: l.b, rec: l, dir: 'peer' };
    m.visible = false;
    scene.add(m);
    linkMeshes.push(m);
  });

  /* 上下层模式下的链路端口标签：只在选中某台交换机时生成（切走就清掉） */
  var linkLabels = [];
  function clearLinkLabels() {
    linkLabels.forEach(function (sp) { scene.remove(sp); });
    linkLabels = [];
  }
  function drawLinkLabels(ip) {
    clearLinkLabels();
    linkMeshes.forEach(function (m) {
      var e = m.userData;
      if (!m.visible || (e.a !== ip && e.b !== ip) || !e.rec) { return; }
      var myPort = (e.a === ip) ? e.rec.a_port : e.rec.b_port;
      var arrow = e.dir === 'up' ? '\u2191 ' : (e.dir === 'down' ? '\u2193 ' : '\u2194 ');
      var p1 = swPos[e.a], p2 = swPos[e.b];
      if (!p1 || !p2) { return; }
      var mid = p1.clone().lerp(p2, 0.5);
      mid.y += 6.2;
      var lb = label(arrow + shortPort(myPort), dirColor(e.dir), 0.34);
      lb.position.copy(mid);
      lb.visible = labOn;
      scene.add(lb);
      linkLabels.push(lb);
    });
  }

  function linksOf(ip) {
    return swLinks.filter(function (l) { return l.a === ip || l.b === ip; });
  }
  function levelOf(ip) {
    var sw = swById[ip] || {};
    return (sw.level === null || sw.level === undefined) ? 40 : sw.level;
  }
  function dirOf(ip, other) {
    var ol = levelOf(other), ml = levelOf(ip);
    if (ol < ml) { return 'up'; }        // 对端层级更高 → 我的上联
    if (ol > ml) { return 'down'; }      // 对端层级更低 → 我的下联
    return 'peer';
  }
  function dirColor(d) { return d === 'up' ? UP_COLOR : (d === 'down' ? DOWN_COLOR : PEER_COLOR); }
  function dirCn(d) { return d === 'up' ? '上联' : (d === 'down' ? '下联' : '平级互联'); }

  /* ---------- 交互 ---------- */
  var ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
  var hovered = null, tip = document.getElementById('tip3d'), info = document.getElementById('info3d');
  var dom = renderer.domElement;

  /* 端口名缩写：GigabitEthernet1/0/24 → GE1/0/24，标签太多时不至于糊成一片 */
  function shortPort(p) {
    return String(p || '')
      .replace(/^HundredGigE/i, 'HGE').replace(/^FortyGigE/i, 'FGE')
      .replace(/^Ten-GigabitEthernet/i, 'XGE').replace(/^GigabitEthernet/i, 'GE')
      .replace(/^Ethernet/i, 'ETH').replace(/^M-GigabitEthernet/i, 'MGE')
      .replace(/^Bridge-Aggregation/i, 'BAGG').replace(/^Vlan-interface/i, 'Vlanif');
  }

  function esc(x) {
    return String(x === null || x === undefined ? '' : x).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  /* Three.js 射线拾取不检查父级可见性 → 自己沿父链判断，否则被隐藏的对象也会被悬停/点中 */
  function effVisible(o) {
    var q = o;
    while (q) { if (q.visible === false) { return false; } q = q.parent; }
    return true;
  }
  function hitAt(ev) {
    var r = dom.getBoundingClientRect();
    mouse.x = ((ev.clientX - r.left) / r.width) * 2 - 1;
    mouse.y = -((ev.clientY - r.top) / r.height) * 2 + 1;
    ray.setFromCamera(mouse, camera);
    var list = pickables.filter(effVisible);
    var hits = ray.intersectObjects(list, false);
    return hits.length ? hits[0].object.userData : null;
  }
  dom.addEventListener('pointermove', function (ev) {
    var hit = hitAt(ev);
    if (!hit || !tip) {
      if (tip) { tip.style.display = 'none'; }
      if (hovered) { hovered = null; }
      return;
    }
    hovered = hit;
    var html = '';
    if (hit.kind === 'vlan') {
      var v = hit.rec || {};
      html = '<b>VLAN ' + esc(v.id) + ' ' + esc(v.name || '') + '</b>'
        + '<div class="muted">承载 ' + (v.switches || []).length + ' 台交换机 · 端口 '
        + (v.ports_count || 0) + ' 个</div>'
        + (v.gateway_host ? '<div class="muted">网关 ' + esc(v.gateway_ip)
           + ' @ ' + esc(v.gateway_host) + '</div>' : '<div class="muted">无三层网关</div>');
    } else if (hit.kind === 'sw') {
      var sw = hit.rec || {};
      var ls = linksOf(sw.ip);
      var nu = 0, nd = 0, np = 0;
      ls.forEach(function (l) {
        var d = dirOf(sw.ip, l.a === sw.ip ? l.b : l.a);
        if (d === 'up') { nu++; } else if (d === 'down') { nd++; } else { np++; }
      });
      html = '<b>' + esc(sw.name || sw.ip) + '</b>'
        + '<div class="muted mono">' + esc(sw.ip) + '</div>'
        + '<div class="muted">' + esc(sw.role || '') + (sw.location ? ' · ' + esc(sw.location) : '') + '</div>'
        + '<div>' + (sw.reach_ok === 1 ? '<span class="pill ok">连通</span>'
            : (sw.reach_ok === 0 ? '<span class="pill bad">连不通</span>'
               : '<span class="pill unk">未探测</span>'))
        + ' <span class="muted">上联 ' + nu + ' · 下联 ' + nd + ' · 平级 ' + np + '</span></div>'
        + '<div class="muted" style="font-size:11.5px">点击看上下层关系（端口 / 时延）</div>';
    } else if (hit.kind === 'link') {
      var lk = hit.rec || {};
      var o1 = swById[lk.a] || {}, o2 = swById[lk.b] || {};
      var d2 = hit.dir || 'peer';
      html = '<b>' + esc(dirCn(d2)) + '</b>'
        + '<div class="muted">' + esc(o1.name || lk.a) + ' ↔ ' + esc(o2.name || lk.b) + '</div>'
        + '<div class="muted mono">' + esc(shortPort(lk.a_port)) + ' ↔ '
        + esc(shortPort(lk.b_port)) + '</div>'
        + '<div>' + (lk.a2b_ok === 1 && lk.b2a_ok === 1
            ? '<span class="pill ok">双向互测通</span>'
            : (lk.a2b_ok === 0 || lk.b2a_ok === 0 ? '<span class="pill bad">不通</span>'
               : '<span class="pill unk">未互测</span>')) + '</div>';
    }
    tip.innerHTML = html;
    tip.style.display = 'block';
    var r2 = box.getBoundingClientRect();
    tip.style.left = (ev.clientX - r2.left + 14) + 'px';
    tip.style.top = (ev.clientY - r2.top + 12) + 'px';
  });
  dom.addEventListener('pointerleave', function () {
    if (tip) { tip.style.display = 'none'; }
  });

  function focus(kind, key) {
    var dimSw = 0.28, dimVl = 0.28;
    switches.forEach(function (sw) { swMesh[sw.ip] && swMesh[sw.ip].scale.setScalar(1); });
    vlans.forEach(function (v) { vlanMesh[v.id] && vlanMesh[v.id].scale.setScalar(1); });
    if (!key) { return; }
    if (kind === 'vlan') {
      vlans.forEach(function (v) {
        var m = vlanMesh[v.id];
        if (m) { m.scale.setScalar(v.id === key ? 1.5 : dimVl); }
      });
      switches.forEach(function (sw) {
        if (swMesh[sw.ip]) { swMesh[sw.ip].scale.setScalar(onVlan(sw.ip, key) ? 1.25 : dimSw); }
      });
    } else {
      var nb = upDownOf(key);
      switches.forEach(function (sw) {
        if (!swMesh[sw.ip]) { return; }
        var sc = 1;
        if (sw.ip === key) { sc = 1.45; }                    // 选中的那台
        else if (nb.indexOf(sw.ip) >= 0) { sc = 1.15; }      // 上/下联邻居
        else { sc = dimSw; }
        swMesh[sw.ip].scale.setScalar(sc);
      });
      vlans.forEach(function (v) {
        var m = vlanMesh[v.id];
        if (m) { m.scale.setScalar(onVlan(key, v.id) ? 1.35 : dimVl); }
      });
    }
  }
  function onVlan(host, vlanId) {
    for (var i = 0; i < switchEdges.length; i++) {
      if (switchEdges[i].host === host && switchEdges[i].vlan === vlanId) { return true; }
    }
    return false;
  }
  function vlansOf(host) {
    return vlans.filter(function (v) { return onVlan(host, v.id); });
  }

  /* ---------- 详情面板 ---------- */
  function renderVlanPanel(v) {
    var rows = (v.switches || []).map(function (h) {
      var sw = swById[h] || {};
      var isGw = (v.gateway_host === h);
      return '<div class="peer"><b>' + esc(sw.name || h) + '</b>'
        + ' <span class="muted mono">' + esc(h) + '</span> '
        + (isGw ? '<span class="pill ok">网关 ' + esc(v.gateway_ip) + '</span>' : '')
        + '<div class="muted" style="font-size:11.5px">' + esc(sw.role || '') + '</div></div>';
    }).join('');
    info.innerHTML = '<div class="hd"><b>VLAN ' + esc(v.id) + '</b>'
      + '<span class="pill unk">' + esc(v.name || '') + '</span></div>'
      + '<table class="kv">'
      + '<tr><td>三层网关</td><td>' + (v.gateway_host
          ? esc(v.gateway_ip) + ' <span class="muted">@ ' + esc(v.gateway_host) + '</span>'
          : '<span class="muted">未配置（二层）</span>') + '</td></tr>'
      + '<tr><td>成员端口</td><td>' + (v.ports_count || 0) + ' 个（tagged '
      + (v.tagged_count || 0) + ' / untagged ' + (v.untagged_count || 0) + '）</td></tr>'
      + '<tr><td>承载设备</td><td>' + (v.switches || []).length + ' 台</td></tr>'
      + '</table><div class="sub">承载该 VLAN 的交换机</div>'
      + (rows || '<div class="muted">无</div>')
      + '<div class="sub" style="margin-top:8px">'
      + '<a href="#" data-act="only-vlan" data-vlan="' + esc(v.id) + '">🎯 只看这个 VLAN 的关系</a></div>';
    info.style.display = 'block';
    focus('vlan', v.id);
  }

  function renderSwPanel(ip) {
    var sw = swById[ip] || {};
    var ls = linksOf(ip);
    function rowsFor(d) {
      return ls.filter(function (l) { return dirOf(ip, l.a === ip ? l.b : l.a) === d; })
        .map(function (l) {
          var other = (l.a === ip) ? l.b : l.a;
          var o = swById[other] || {};
          var myPort = (l.a === ip) ? l.a_port : l.b_port;
          var opPort = (l.a === ip) ? l.b_port : l.a_port;
          var ms = (l.a === ip) ? l.a2b_ms : l.b2a_ms;
          var ok = (l.a2b_ok === 1 && l.b2a_ok === 1);
          return '<div class="peer"><b>' + esc(o.name || other) + '</b>'
            + ' <span class="muted mono">' + esc(other) + '</span> '
            + (ok ? '<span class="pill ok">通' + (ms ? ' ' + ms + 'ms' : '') + '</span>'
                  : '<span class="pill bad">' + ((l.a2b_ok === 0 || l.b2a_ok === 0) ? '不通' : '未互测') + '</span>')
            + '<div class="muted mono" style="font-size:11.5px">本端 '
            + esc(shortPort(myPort) || '-') + ' → 对端 ' + esc(shortPort(opPort) || '-')
            + '</div></div>';
        }).join('');
    }
    var ups = rowsFor('up'), downs = rowsFor('down'), peers = rowsFor('peer');
    var mine = vlansOf(ip);
    var gw = mine.filter(function (v) { return v.gateway_host === ip; });
    info.innerHTML = '<div class="hd"><b>' + esc(sw.name || ip) + '</b>'
      + '<span class="pill unk">' + esc(sw.role || '') + '</span></div>'
      + '<table class="kv">'
      + '<tr><td>管理 IP</td><td class="mono">' + esc(ip) + '</td></tr>'
      + '<tr><td>位置</td><td>' + esc(sw.location || '-') + '</td></tr>'
      + '<tr><td>连通性</td><td>' + (sw.reach_ok === 1 ? '<span class="pill ok">可达</span>'
          : (sw.reach_ok === 0 ? '<span class="pill bad">连不通</span>'
             : '<span class="pill unk">未探测</span>'))
      + (sw.reach_ms ? ' <span class="muted">' + sw.reach_ms + ' ms</span>' : '') + '</td></tr>'
      + '<tr><td>上/下/平级</td><td>' + ls.filter(function (l) {
            return dirOf(ip, l.a === ip ? l.b : l.a) === 'up'; }).length + ' / '
      + ls.filter(function (l) { return dirOf(ip, l.a === ip ? l.b : l.a) === 'down'; }).length
      + ' / ' + ls.filter(function (l) { return dirOf(ip, l.a === ip ? l.b : l.a) === 'peer'; }).length
      + '</td></tr>'
      + '<tr><td>下挂终端</td><td>' + (sw.access || 0) + ' 个（MAC 表项 ' + (sw.fdb || 0) + '）</td></tr>'
      + '<tr><td>承载 VLAN</td><td>' + mine.length + ' 个'
      + (gw.length ? '（其中网关 ' + gw.length + ' 个：'
          + gw.slice(0, 6).map(function (v) { return esc(v.id); }).join(', ')
          + (gw.length > 6 ? '…' : '') + '）' : '') + '</td></tr>'
      + '</table>'
      + '<div class="sub" style="color:#ff9f43">↑ 上联（往上层设备）</div>'
      + (ups || '<div class="muted">无（已是顶层，或未采集到链路）</div>')
      + '<div class="sub" style="color:#2dd4bf;margin-top:8px">↓ 下联（往下层设备）</div>'
      + (downs || '<div class="muted">无</div>')
      + '<div class="sub" style="margin-top:8px">↔ 平级互联</div>'
      + (peers || '<div class="muted">无</div>')
      + '<div class="sub" style="margin-top:8px">'
      + '<a href="#" data-act="only-sw" data-ip="' + esc(ip) + '">🎯 只看这台交换机的上下层</a></div>';
    info.style.display = 'block';
    focus('sw', ip);
  }

  dom.addEventListener('click', function (ev) {
    var hit = hitAt(ev);
    if (!hit || !info) { if (info) { info.style.display = 'none'; } focus(null); return; }
    if (hit.kind === 'vlan') { renderVlanPanel(hit.rec || {}); }
    else if (hit.kind === 'sw') { renderSwPanel(hit.ip); }
  });
  if (info) {
    info.addEventListener('click', function (ev) {
      var a = ev.target.closest ? ev.target.closest('a[data-act]') : null;
      if (!a) { return; }
      ev.preventDefault();
      var act = a.getAttribute('data-act');
      if (act === 'only-vlan') {
        var sel = document.getElementById('selvlan');
        if (sel) { sel.value = String(a.getAttribute('data-vlan')); }
        VIEW.vlan = String(a.getAttribute('data-vlan'));
        VIEW.sw = '';
        var sel2 = document.getElementById('selsw');
        if (sel2) { sel2.value = ''; }
        applyView(true);
      } else if (act === 'only-sw') {
        var s3 = document.getElementById('selsw');
        if (s3) { s3.value = String(a.getAttribute('data-ip')); }
        VIEW.sw = String(a.getAttribute('data-ip'));
        VIEW.vlan = '';
        var s4 = document.getElementById('selvlan');
        if (s4) { s4.value = ''; }
        applyView(true);
      }
    });
  }

  /* ==================== 视图状态：图例开关 + 单 VLAN + 单交换机 ==================== */
  var VIEW = { hidden: {}, vlan: '', sw: '', onlyRouted: false };
  var labOn = true;

  function applyView(fitCam) {
    var hv = VIEW.vlan === '' ? null : parseInt(VIEW.vlan, 10);
    var hs = VIEW.sw || '';
    var stat = [];

    /* 交换机节点 */
    var swKept = 0;
    switches.forEach(function (sw) {
      var m = swMesh[sw.ip];
      if (!m) { return; }
      var keep = true;
      if (sw.reach_ok === 1 && VIEW.hidden.swOk) { keep = false; }
      if (sw.reach_ok === 0 && VIEW.hidden.swBad) { keep = false; }
      if (sw.reach_ok !== 0 && sw.reach_ok !== 1 && VIEW.hidden.swUnk) { keep = false; }
      if (hv !== null && !onVlan(sw.ip, hv)) { keep = false; }
      if (hs && sw.ip !== hs && upDownOf(hs).indexOf(sw.ip) < 0) { keep = false; }
      m.visible = keep;
      if (swLabels[sw.ip]) { swLabels[sw.ip].visible = keep && labOn; }
      if (keep) { swKept++; }
    });

    /* VLAN 圆盘 */
    var vlKept = 0;
    vlans.forEach(function (v) {
      var m = vlanMesh[v.id];
      if (!m) { return; }
      var keep = true;
      if (hv !== null && v.id !== hv) { keep = false; }
      /* 上下层模式：VLAN 圆盘与 VLAN 系连线全部收起 —— 一台核心就带 28 个 VLAN，
         全画出来会把这台交换机的上/下联线彻底淹没（实测过）。VLAN 信息看右侧面板。 */
      if (hs) { keep = false; }
      if (VIEW.onlyRouted && !v.gateway_host) { keep = false; }
      m.visible = keep;
      if (vlanLabels[v.id]) { vlanLabels[v.id].visible = keep && labOn; }
      if (keep) { vlKept++; }
    });

    /* 承载线 */
    carrierMeshes.forEach(function (m) {
      var e = m.userData, keep = !VIEW.hidden.carrier && !hs;
      if (hv !== null && e.vlan !== hv) { keep = false; }
      if (hs && e.host !== hs) { keep = false; }
      m.visible = keep;
    });
    /* 三层网关管 */
    routeMeshes.forEach(function (m) {
      var e = m.userData, keep = !VIEW.hidden.route && !hs;
      if (hv !== null && e.vlan !== hv) { keep = false; }
      if (hs && e.host !== hs) { keep = false; }
      m.visible = keep;
    });
    /* VLAN 间互访弧线 */
    pairMeshes.forEach(function (m) {
      var e = m.userData, keep = !VIEW.hidden.pair && !hs;
      if (hv !== null && e.a !== hv && e.b !== hv) { keep = false; }
      if (hs && e.host !== hs) { keep = false; }
      m.visible = keep;
    });
    /* 交换机之间的链路：只在看某台交换机时显示 */
    linkMeshes.forEach(function (m) {
      var e = m.userData;
      var on = !!hs && (e.a === hs || e.b === hs);
      m.visible = on;
      if (on) {
        var d = dirOf(hs, e.a === hs ? e.b : e.a);
        e.dir = d;
        m.material.color.setHex(dirColor(d));
        m.material.emissive.setHex(new THREE.Color(dirColor(d)).multiplyScalar(0.55).getHex());
      }
    });

    if (hs) { drawLinkLabels(hs); } else { clearLinkLabels(); }

    /* 状态提示 */
    if (hv !== null) {
      var vv = null;
      for (var i = 0; i < vlans.length; i++) { if (vlans[i].id === hv) { vv = vlans[i]; } }
      stat.push('只看 <b>VLAN ' + hv + '</b>'
        + (vv ? '（承载 ' + (vv.switches || []).length + ' 台'
                + (vv.gateway_host ? '，网关 ' + esc(vv.gateway_ip) : '，无网关') + '）' : ''));
    }
    if (hs) {
      var s2 = swById[hs] || {};
      stat.push('<b>上下层视图</b>：' + esc(s2.name || hs)
        + (s2.role ? '（' + esc(s2.role) + '）' : '')
        + ' —— 上联 ' + swCount(hs, 'up') + ' / 下联 ' + swCount(hs, 'down')
        + ' / 平级 ' + swCount(hs, 'peer')
        + '，承载 VLAN ' + vlansOf(hs).length + ' 个'
        + '（VLAN 图层已临时收起，点「✕ 取消筛选」回到全景）');
    }
    var hid = [];
    if (VIEW.hidden.swOk) { hid.push('可达交换机'); }
    if (VIEW.hidden.swBad) { hid.push('连不通交换机'); }
    if (VIEW.hidden.carrier) { hid.push('承载线'); }
    if (VIEW.hidden.route) { hid.push('三层网关'); }
    if (VIEW.hidden.pair) { hid.push('VLAN 互访'); }
    if (hid.length) { stat.push('已隐藏：' + hid.join('、')); }
    if (!stat.length) {
      stat.push('全部 ' + switches.length + ' 台设备 / ' + vlans.length
        + ' 个 VLAN（点图例可隐藏图层，用下方下拉可只看单个 VLAN 或某台交换机的上下层）');
    }
    var stEl = document.getElementById('vlanstat');
    if (stEl) { stEl.innerHTML = stat.join('　｜　'); }

    if (fitCam !== false) {
      if (hv !== null && vlanPos[hv]) { fitTo(vlanPos[hv], 38); }
      else if (hs && swPos[hs]) { fitTo(swPos[hs], 48); }
    }
  }
  function swCount(ip, d) {
    return linksOf(ip).filter(function (l) {
      return dirOf(ip, l.a === ip ? l.b : l.a) === d; }).length;
  }
  function upDownOf(ip) {
    return linksOf(ip).map(function (l) { return l.a === ip ? l.b : l.a; });
  }

  /* ---------- 图例开关（点一项切一层的显示） ---------- */
  (function bindLegend() {
    var els = document.querySelectorAll('.lg[data-k]');
    Array.prototype.forEach.call(els, function (el) {
      el.classList.add('tog');
      el.addEventListener('click', function () {
        var k = el.getAttribute('data-k');
        VIEW.hidden[k] = !VIEW.hidden[k];
        el.classList.toggle('off', !!VIEW.hidden[k]);
        applyView(false);
      });
    });
  })();

  /* ---------- 下拉：只看某个 VLAN / 只看某台交换机的上下层 ---------- */
  var selVlan = document.getElementById('selvlan');
  if (selVlan) {
    selVlan.addEventListener('change', function () {
      VIEW.vlan = selVlan.value || '';
      if (VIEW.vlan) {
        VIEW.sw = '';
        var s2 = document.getElementById('selsw');
        if (s2) { s2.value = ''; }
      }
      applyView(true);
    });
  }
  var selSw = document.getElementById('selsw');
  if (selSw) {
    selSw.addEventListener('change', function () {
      VIEW.sw = selSw.value || '';
      if (VIEW.sw) {
        VIEW.vlan = '';
        var s3 = document.getElementById('selvlan');
        if (s3) { s3.value = ''; }
      }
      if (VIEW.sw) { renderSwPanel(VIEW.sw); } else if (info) { info.style.display = 'none'; }
      applyView(true);
    });
  }

  /* ---------- 按钮 ---------- */
  var btnRot = document.getElementById('btnrot');
  var btnReset = document.getElementById('btnreset');
  var btnLab = document.getElementById('btnlab');
  var btnRouted = document.getElementById('btnrouted');
  var btnClear = document.getElementById('btnclear');
  if (btnRot) {
    btnRot.addEventListener('click', function () {
      controls.autoRotate = !controls.autoRotate;
      btnRot.textContent = controls.autoRotate ? '⏸ 停止旋转' : '▶ 开始旋转';
    });
  }
  if (btnReset) {
    btnReset.addEventListener('click', function () {
      clearAll(false);
      fitAll();
    });
  }
  if (btnLab) {
    btnLab.addEventListener('click', function () {
      labOn = !labOn;
      labels.forEach(function (l) { l.visible = labOn; });
      linkLabels.forEach(function (l) { l.visible = labOn; });
      btnLab.textContent = labOn ? '🏷 隐藏标签' : '🏷 显示标签';
      applyView(false);
    });
  }
  if (btnRouted) {
    btnRouted.addEventListener('click', function () {
      VIEW.onlyRouted = !VIEW.onlyRouted;
      btnRouted.textContent = VIEW.onlyRouted ? '🌐 显示全部 VLAN' : '🌐 只看有网关的 VLAN';
      applyView(false);
    });
  }
  if (btnClear) {
    btnClear.addEventListener('click', function () { clearAll(true); });
  }
  function clearAll(fit) {
    VIEW.hidden = {}; VIEW.vlan = ''; VIEW.sw = ''; VIEW.onlyRouted = false;
    Array.prototype.forEach.call(document.querySelectorAll('.lg[data-k]'), function (el) {
      el.classList.remove('off');
    });
    if (selVlan) { selVlan.value = ''; }
    if (selSw) { selSw.value = ''; }
    if (btnRouted) { btnRouted.textContent = '🌐 只看有网关的 VLAN'; }
    if (info) { info.style.display = 'none'; }
    switches.forEach(function (sw) { swMesh[sw.ip] && swMesh[sw.ip].scale.setScalar(1); });
    vlans.forEach(function (v) { vlanMesh[v.id] && vlanMesh[v.id].scale.setScalar(1); });
    applyView(false);
    if (fit) { fitAll(); }
  }

  applyView(false);

  window.addEventListener('resize', function () {
    camera.aspect = W() / H(); camera.updateProjectionMatrix();
    renderer.setSize(W(), H());
  });

  (function tick() {
    requestAnimationFrame(tick);
    controls.update();
    renderer.render(scene, camera);
  })();
})();
"""

ALERT_PAGE_JS = r"""
function alAck(id, btn) {
  if (!confirm('确认这条告警已人工处理？\n\n· 确认后机器人不再重复推送该告警\n· 会同时在群里发一条「已人工确认」通知')) return false;
  btn.disabled = true; btn.textContent = '处理中…';
  fetch('/alerts/ack', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: id, notify: true })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { location.reload(); return; }
    alert(d.message || '操作失败');
    btn.disabled = false; btn.textContent = '👌 确认';
  }).catch(function (e) {
    alert('网络错误：' + e);
    btn.disabled = false; btn.textContent = '👌 确认';
  });
  return false;
}
function alFilter(lv) {
  var rows = document.querySelectorAll('tr[data-al]');
  rows.forEach(function (tr) {
    var show = !lv || tr.getAttribute('data-lv') === lv;
    tr.style.display = show ? '' : 'none';
  });
  if (typeof alCount === 'function') alCount();
}
function alTickAll(master) {
  document.querySelectorAll('input.alck').forEach(function (cb) {
    if (cb.closest('tr').style.display !== 'none') cb.checked = master.checked;
  });
  alCount();
}
function alCount() {
  var n = 0;
  document.querySelectorAll('input.alck').forEach(function (cb) {
    if (cb.checked && cb.closest('tr').style.display !== 'none') n++;
  });
  var el = document.getElementById('alckn');
  if (el) el.textContent = n;
}
function alBatch(btn) {
  var ids = [];
  document.querySelectorAll('input.alck').forEach(function (cb) {
    if (cb.checked && cb.closest('tr').style.display !== 'none') ids.push(parseInt(cb.value));
  });
  if (!ids.length) { alert('请先勾选要确认的告警'); return false; }
  var notify = document.getElementById('alnotify').checked;
  if (!confirm('确认批量人工处理 ' + ids.length + ' 条告警？\n\n· 确认后机器人不再重复推送\n· '
      + (notify ? '会在群里发一条汇总确认通知' : '不发群通知'))) return false;
  btn.disabled = true; btn.textContent = '处理中…';
  fetch('/alerts/ack_batch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids: ids, notify: notify })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { location.reload(); return; }
    alert(d.message || '操作失败');
    btn.disabled = false; btn.textContent = '👌 批量确认';
  }).catch(function (e) {
    alert('网络错误：' + e);
    btn.disabled = false; btn.textContent = '👌 批量确认';
  });
  return false;
}
/* 告警屏蔽：屏蔽期内相关告警不推送机器人（网页告警中心照常记录），可随时取消 */
function alMute(id, btn) {
  var h = prompt('屏蔽多久？（单位：小时）\n\n常用 1 / 2 / 4 / 8 / 24；填 0 = 长期屏蔽，需手工取消', '2');
  if (h === null) return false;
  var hours = parseFloat(h);
  if (isNaN(hours) || hours < 0) { alert('请填 0 或正数小时数'); return false; }
  var scope = 'dev_kind';
  if (!confirm('屏蔽范围：\n\n【确定】= 该设备的「这类」告警\n【取消】= 这台设备的「全部」告警（适合维护窗口）')) {
    scope = 'dev';
  }
  btn.disabled = true; btn.textContent = '处理中…';
  fetch('/alerts/mute', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: id, hours: hours, scope: scope })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { location.reload(); return; }
    alert(d.message || '操作失败');
    btn.disabled = false; btn.textContent = '🔇 屏蔽';
  }).catch(function (e) {
    alert('网络错误：' + e);
    btn.disabled = false; btn.textContent = '🔇 屏蔽';
  });
  return false;
}
function alUnmute(muteId, alertId, btn) {
  if (!confirm('取消屏蔽？\n\n取消后相关告警恢复推送到钉钉机器人')) return false;
  var body = muteId ? { mute_id: muteId } : { id: alertId };
  btn.disabled = true; btn.textContent = '处理中…';
  fetch('/alerts/unmute', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { location.reload(); return; }
    alert(d.message || '操作失败');
    btn.disabled = false; btn.textContent = '🔊 取消屏蔽';
  }).catch(function (e) {
    alert('网络错误：' + e);
    btn.disabled = false; btn.textContent = '🔊 取消屏蔽';
  });
  return false;
}
"""


# ARP / 对外流量页：后台采集时的自动轮询与前端过滤
ARP_PAGE_JS = r"""
/* ARP / 对外流量：
   ① 页面已经预加载了「上次检测内容」（服务端渲染）
   ② 打开页面立刻检测实时内容（轻量探测，约 15 秒）——KPI 先就地刷成实时值
   ③ 若与上次内容有变更：等服务端完整采集完，再**局部加载**新的实时内容
      （只换 #arpbody，不整页跳、不丢滚动位置；脚本挂在骨架里所以不会被冲掉） */
(function () {
  var bar = document.getElementById('arpbar');
  var body = document.getElementById('arpbody');
  if (!bar || !body) { return; }
  var msg = document.getElementById('arpmsg');
  var diffBox = document.getElementById('arpdiff');
  var dot = document.getElementById('arpdot');
  var btnFast = document.getElementById('arpfast');
  var baseTs = bar.getAttribute('data-base') || '';
  var AUTO = parseInt(bar.getAttribute('data-auto') || '0', 10) || 0;   /* 心跳间隔(秒)，0=只检测一次 */
  var PROBE = 1, COLLECT = 2, DONE = 3;
  var phase = PROBE;
  var tPhase = Date.now();
  var PROBE_LIMIT = 70000;        /* 等实时探测最多 70 秒（实测约 15 秒） */
  var COLLECT_LIMIT = 330000;     /* 等完整采集最多 5.5 分钟（实测 100~160 秒） */
  var diffs = [];
  var poll = null, hb = null;

  function waited() { return Math.round((Date.now() - tPhase) / 1000); }
  function setState(cls, html) {
    bar.setAttribute('data-state', cls);
    if (dot) { dot.className = 'arpdot ' + cls; }
    if (msg) { msg.innerHTML = html; }
  }
  function setDiff(list) {
    diffs = list || [];
    if (diffBox) {
      diffBox.innerHTML = diffs.map(function (x) {
        return '<span class="pill diff">' + x + '</span>';
      }).join(' ');
    }
  }
  function put(id, v) {
    var e = document.getElementById(id);
    if (e) { e.textContent = (v === null || v === undefined || v === '') ? '-' : v; }
  }
  function putHtml(id, html) {
    var e = document.getElementById(id);
    if (e && html) { e.innerHTML = html; }
  }
  /* 实时值就地刷 KPI：探测只要十几秒，不必等 2~3 分钟的完整采集 */
  function patchKpi(k) {
    if (!k) { return; }
    var live = ' <span class="pill live">实时</span>';
    put('k-arp', k.arp_count);
    put('k-rate', (k.reg_rate === null || k.reg_rate === undefined) ? null : (k.reg_rate + '%'));
    put('k-fw', k.fw_total);
    put('k-wan', k.wan_first);
    putHtml('k-rate-sub', 'ARP 中已登记 ' + k.reg_hit + ' / ' + k.reg_arp
      + '；登记表共 ' + k.reg_total + ' 条' + live);
    putHtml('k-fw-sub', 'TCP ' + (k.fw_tcp === null ? '-' : k.fw_tcp)
      + ' · UDP ' + (k.fw_udp === null ? '-' : k.fw_udp) + live);
    putHtml('k-wan-sub', ((k.wan_sub || '-') + live));
  }
  /* 加载实时内容：只换内容区（片段由服务端同一份渲染产生） */
  function loadReal(why, newTs) {
    setState('load', '正在加载实时内容…');
    fetch('/arp?frag=1&_=' + Date.now(), { cache: 'no-store' })
      .then(function (r) { return r.text(); })
      .then(function (html) {
        body.innerHTML = html;
        phase = DONE;
        /* 状态条在 #arpbody 之外，片段替换不会重渲染它 —— 必须手动把新的
           内容时间写回，否则每次心跳都会再触发一次无谓的「加载实时内容」。 */
        if (newTs) {
          baseTs = newTs;
          bar.setAttribute('data-base', newTs);
        }
        var t = new Date().toTimeString().slice(0, 8);
        setState('done', '已加载实时内容（' + t + '）' + (why ? '：' + why : ''));
        scheduleHeartbeat();
      })
      .catch(function () { location.reload(); });
  }
  function scheduleHeartbeat() {
    if (hb) { clearInterval(hb); hb = null; }
    if (!AUTO) { return; }
    hb = setInterval(function () {
      if (document.hidden) { return; }          /* 标签页在后台就不折腾设备 */
      restart(false);
    }, AUTO * 1000);
  }
  function stopPoll() {
    if (poll) { clearInterval(poll); poll = null; }
  }
  function bindRetry() {
    var a = document.getElementById('arpagain');
    if (a) {
      a.onclick = function (ev) { ev.preventDefault(); restart(true); };
    }
  }
  function tick(force) {
    if (phase === DONE && !force) { return; }
    fetch('/api/arp/live' + (force ? '?force=1' : ''), { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j.ok) {
          stopPoll();
          setState('warn', '实时检测失败：' + (j.error || '未知错误')
            + '（<a href="#" id="arpagain">重试</a>）');
          return bindRetry();
        }
        if (j.kpi) { patchKpi(j.kpi); }
        /* 服务端那份内容已经换新（我们触发的采集完成了，或别人触发的）→ 直接加载 */
        if (j.base_ts && j.base_ts !== baseTs) {
          stopPoll();
          if (j.diff && j.diff.length) { setDiff(j.diff); }
          return loadReal('检测到内容有变更', j.base_ts);
        }
        if (phase === PROBE) {
          if (!j.probe || !j.fresh) {
            if (waited() * 1000 > PROBE_LIMIT) {
              stopPoll();
              setState('warn', '实时探测超时（设备可能繁忙）'
                + '（<a href="#" id="arpagain">重试</a>）');
              return bindRetry();
            }
            setState('busy', '正在检测实时内容…' + (j.running ? '（探测进行中）' : '')
              + ' 已等待 ' + waited() + ' 秒');
            return;
          }
          if (j.changed) {                       /* 检出变更 → 等服务端完整采集 */
            setDiff(j.diff);
            if (j.scheduled === false) {
              /* 距上次完整采集不足最小间隔：不空等，交给心跳过一会再来 */
              stopPoll();
              setState('wait', '检测到 ' + (j.diff || []).length + ' 项变更，但距上次完整采集'
                + '不足 ' + Math.round((j.min_interval || 600) / 60) + ' 分钟，约 '
                + Math.max(1, Math.ceil((j.retry_in || 0) / 60)) + ' 分钟后自动更新；'
                + '上方 KPI 已是实时值。');
              return scheduleHeartbeat();
            }
            phase = COLLECT;
            tPhase = Date.now();
            setState('busy', '检测到 ' + (j.diff || []).length
              + ' 项变更，正在采集完整实时内容…（约 2~3 分钟）');
            return;
          }
          stopPoll();
          setDiff([]);
          setState('ok', '实时内容与上次检测一致（探测于 ' + j.probe.ts + '，用时 '
            + j.probe.elapsed + ' 秒）；上方 KPI 已更新为实时值。');
          return scheduleHeartbeat();
        }
        /* COLLECT：等完整采集出来的新内容 */
        if (waited() * 1000 > COLLECT_LIMIT) {
          stopPoll();
          setState('warn', '实时内容加载超时（完整采集可能失败），可点「🔄 完整重新采集」'
            + '（<a href="#" id="arpagain">重试</a>）');
          return bindRetry();
        }
        setState('busy', '正在采集完整实时内容… 已等待 ' + waited() + ' 秒（约 2~3 分钟）');
      })
      .catch(function () {
        setState('warn', '实时检测请求失败，正在自动重试…');
      });
  }
  function restart(force) {
    stopPoll();
    phase = PROBE;
    tPhase = Date.now();
    if (force) { setDiff([]); }
    poll = setInterval(function () { tick(false); }, 3000);
    tick(force);
  }
  if (btnFast) {
    btnFast.onclick = function (ev) { ev.preventDefault(); restart(true); };
  }
  restart(false);          /* 打开页面即检测实时内容 */
})();
"""


# 3D 网络拓扑（three.js 本机内置，按物理位置分区渲染）
TOPO_JS = r"""
(function () {
  var box = document.getElementById('c3d');
  if (!box) { return; }
  if (!window.THREE) {
    box.innerHTML = "<div class='muted' style='padding:24px'>3D 引擎未加载"
      + "（static/three.min.js 缺失），请检查部署包。</div>";
    return;
  }
  var DATA = window.TOPO_DATA || { nodes: [], links: [] };
  var nodes = DATA.nodes || [], links = DATA.links || [];
  if (!nodes.length) {
    box.innerHTML = "<div class='muted' style='padding:24px'>暂无拓扑数据，"
      + "采集完成后本页自动刷新。</div>";
    return;
  }

  var W = function () { return box.clientWidth || 960; };
  var H = function () { return Math.max(460, Math.min(760, window.innerHeight - 250)); };

  var scene = new THREE.Scene();
  scene.background = new THREE.Color(0x061529);
  scene.fog = new THREE.Fog(0x061529, 190, 620);

  var camera = new THREE.PerspectiveCamera(46, W() / H(), 0.5, 1400);
  camera.position.set(2, 66, 114);

  var renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setSize(W(), H());
  box.appendChild(renderer.domElement);

  var controls = new THREE.OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.maxPolarAngle = Math.PI * 0.495;
  controls.minDistance = 18;
  controls.maxDistance = 360;
  controls.autoRotate = true;
  controls.autoRotateSpeed = 0.45;
  controls.target.set(-8, 4, 0);

  scene.add(new THREE.HemisphereLight(0xa8dcff, 0x0a1a30, 0.98));
  var d1 = new THREE.DirectionalLight(0xffffff, 0.66);
  d1.position.set(60, 110, 60); scene.add(d1);
  var d2 = new THREE.DirectionalLight(0x39c6ff, 0.32);
  d2.position.set(-70, 40, -60); scene.add(d2);

  var plane = new THREE.Mesh(new THREE.PlaneGeometry(520, 520),
    new THREE.MeshBasicMaterial({ color: 0x08203c, transparent: true, opacity: 0.6 }));
  plane.rotation.x = -Math.PI / 2; plane.position.y = -0.06; scene.add(plane);
  var grid = new THREE.GridHelper(520, 104, 0x2a5f96, 0x14395f);
  grid.material.transparent = true; grid.material.opacity = 0.45; scene.add(grid);

  /* ================= 角色 → 颜色 / 图标 ================= */
  var ROLE_COLOR = [
    ['防火墙', 0xff5c68], ['控制器', 0x2bf5b6], ['无线', 0x2bf5b6],
    ['核心', 0xffa23e], ['服务器', 0x38bdf8], ['代码', 0x818cf8],
    ['POE', 0xa78bfa], ['汇聚', 0x12b7ff], ['展厅', 0xf472b6], ['接入', 0x2dd4bf]
  ];
  function roleColor(role) {
    var s = (role || '').toUpperCase();
    for (var i = 0; i < ROLE_COLOR.length; i++) {
      if (s.indexOf(ROLE_COLOR[i][0].toUpperCase()) >= 0) { return ROLE_COLOR[i][1]; }
    }
    return 0x7dd3fc;
  }
  function iconKind(role) {
    var s = (role || '');
    if (s.indexOf('防火墙') >= 0) { return 'firewall'; }
    if (s.indexOf('控制器') >= 0 || s.indexOf('无线') >= 0) { return 'wifi'; }
    if (s.indexOf('核心') >= 0) { return 'core'; }
    if (s.indexOf('服务器') >= 0 || s.indexOf('代码') >= 0) { return 'server'; }
    if (s.toUpperCase().indexOf('POE') >= 0) { return 'poe'; }
    if (s.indexOf('汇聚') >= 0) { return 'agg'; }
    if (s.indexOf('展厅') >= 0) { return 'exhibit'; }
    return 'access';
  }
  function isSwitch(n) {
    var s = (n.role || '');
    return s.indexOf('防火墙') < 0 && s.indexOf('控制器') < 0 && s.indexOf('无线') < 0;
  }
  function css(c) { return '#' + ('000000' + c.toString(16)).slice(-6); }
  function shortName(n) {
    var nm = (n.name || '').trim();
    if (!nm || nm.toUpperCase() === 'H3C') { return n.ip; }
    return nm;
  }

  /* ================= 设备图标（画在 canvas 上，作为始终面向镜头的面板） ================= */
  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y); ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r); ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h); ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r); ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  function iconCanvas(kind, color) {
    var S = 200, cv = document.createElement('canvas');
    cv.width = S; cv.height = S;
    var ctx = cv.getContext('2d');
    var c = css(color), line = 6;
    ctx.lineWidth = line; ctx.strokeStyle = c; ctx.lineCap = 'round';
    ctx.fillStyle = 'rgba(8,26,48,.94)';
    ctx.shadowColor = c; ctx.shadowBlur = 14;

    function ports(x0, y0, n, pw, ph, gap, rows) {
      ctx.save();
      ctx.shadowBlur = 0;
      ctx.fillStyle = c;
      for (var r = 0; r < (rows || 1); r++) {
        for (var i = 0; i < n; i++) {
          ctx.fillRect(x0 + i * (pw + gap), y0 + r * (ph + 5), pw, ph);
        }
      }
      ctx.restore();
    }
    function chassis(x, y, w, h, n, rows) {
      roundRect(ctx, x, y, w, h, 8);
      ctx.fill(); ctx.stroke();
      ports(x + 14, y + h - (rows || 1) * 16 - 12, n, 10, 11, 6, rows);
    }

    if (kind === 'firewall') {                       // 盾牌 + 防火墙砖墙
      ctx.beginPath();
      ctx.moveTo(100, 22);
      ctx.lineTo(170, 52);
      ctx.lineTo(170, 104);
      ctx.quadraticCurveTo(170, 156, 100, 180);
      ctx.quadraticCurveTo(30, 156, 30, 104);
      ctx.lineTo(30, 52);
      ctx.closePath();
      ctx.fill(); ctx.stroke();
      ctx.save(); ctx.shadowBlur = 0; ctx.fillStyle = c;
      ctx.fillRect(50, 74, 100, 11);
      ctx.fillRect(50, 96, 100, 11);
      ctx.fillRect(50, 118, 100, 11);
      ctx.restore();
    } else if (kind === 'core') {                    // 核心机箱：满配端口 + 背板
      chassis(18, 46, 164, 108, 12, 2);
      ctx.save(); ctx.shadowBlur = 0; ctx.strokeStyle = c; ctx.lineWidth = 5;
      ctx.beginPath(); ctx.moveTo(40, 30); ctx.lineTo(160, 30); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(40, 172); ctx.lineTo(160, 172); ctx.stroke();
      ctx.restore();
    } else if (kind === 'agg') {                     // 汇聚：机箱 + 上行口
      chassis(18, 62, 164, 76, 10, 1);
      ctx.save(); ctx.shadowBlur = 0; ctx.strokeStyle = c; ctx.lineWidth = 5;
      ctx.beginPath(); ctx.moveTo(100, 62); ctx.lineTo(100, 34); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(86, 46); ctx.lineTo(100, 32); ctx.lineTo(114, 46); ctx.stroke();
      ctx.restore();
    } else if (kind === 'access') {                  // 接入：扁平机箱 + 单排口
      chassis(16, 76, 168, 60, 12, 1);
    } else if (kind === 'poe') {                     // POE：机箱 + 闪电
      chassis(16, 84, 168, 52, 10, 1);
      ctx.save(); ctx.shadowBlur = 0; ctx.fillStyle = c;
      ctx.beginPath();
      ctx.moveTo(104, 20); ctx.lineTo(74, 66); ctx.lineTo(96, 66);
      ctx.lineTo(86, 100); ctx.lineTo(118, 56); ctx.lineTo(95, 56);
      ctx.closePath(); ctx.fill();
      ctx.restore();
    } else if (kind === 'wifi') {                    // 无线控制器：半球 + 信号弧
      ctx.beginPath();
      ctx.arc(100, 140, 48, Math.PI, 0);
      ctx.closePath(); ctx.fill(); ctx.stroke();
      ctx.save(); ctx.shadowBlur = 4;
      for (var k = 1; k <= 3; k++) {
        ctx.beginPath();
        ctx.arc(100, 140, 24 + k * 22, Math.PI * 1.18, Math.PI * 1.82);
        ctx.stroke();
      }
      ctx.restore();
      ctx.save(); ctx.shadowBlur = 0; ctx.fillStyle = c;
      ctx.fillRect(88, 156, 24, 8);
      ctx.restore();
    } else if (kind === 'server') {                  // 服务器/机架：塔式 + 槽位 + LED
      roundRect(ctx, 46, 22, 108, 162, 10);
      ctx.fill(); ctx.stroke();
      ctx.save(); ctx.shadowBlur = 0; ctx.strokeStyle = c; ctx.lineWidth = 5;
      for (var r2 = 0; r2 < 4; r2++) {
        var yy = 44 + r2 * 34;
        ctx.beginPath(); ctx.moveTo(62, yy); ctx.lineTo(138, yy); ctx.stroke();
        ctx.fillStyle = c;
        ctx.beginPath(); ctx.arc(72, yy + 16, 5, 0, Math.PI * 2); ctx.fill();
      }
      ctx.restore();
    } else {                                         // 展厅汇聚：机箱 + 屏幕
      chassis(16, 84, 168, 52, 10, 1);
      ctx.save(); ctx.shadowBlur = 0;
      roundRect(ctx, 58, 22, 84, 48, 6);
      ctx.strokeStyle = c; ctx.lineWidth = 5; ctx.stroke();
      ctx.fillStyle = c;
      ctx.fillRect(68, 34, 64, 6); ctx.fillRect(68, 46, 44, 6);
      ctx.fillRect(96, 70, 8, 14);
      ctx.restore();
    }
    roundRect(ctx, 4, 4, S - 8, S - 8, 26);
    ctx.shadowBlur = 0; ctx.lineWidth = 3;
    ctx.strokeStyle = 'rgba(120,200,255,.34)';
    ctx.stroke();
    return cv;
  }

  function addSprite(canvas, p, worldH, label) {
    var tex = new THREE.CanvasTexture(canvas);
    tex.minFilter = THREE.LinearFilter;
    var sp = new THREE.Sprite(new THREE.SpriteMaterial({
      map: tex, transparent: true, depthTest: !!label ? false : true,
      depthWrite: false }));
    sp.scale.set(worldH * (canvas.width / canvas.height), worldH, 1);
    sp.position.copy(p);
    sp.renderOrder = label ? 30 : 25;
    scene.add(sp);
    return sp;
  }

  function addTextLabel(text, p, color, k) {
    var pad = 12, fs = 38;
    var cv = document.createElement('canvas'), ctx = cv.getContext('2d');
    var font = '600 ' + fs + 'px "Microsoft YaHei","PingFang SC",sans-serif';
    ctx.font = font;
    cv.width = Math.ceil(ctx.measureText(text).width) + pad * 2;
    cv.height = fs + pad * 2;
    ctx = cv.getContext('2d');
    ctx.font = font;
    ctx.fillStyle = 'rgba(6,21,41,.78)';
    ctx.strokeStyle = 'rgba(65,190,255,.6)';
    ctx.lineWidth = 2.5;
    roundRect(ctx, 1.5, 1.5, cv.width - 3, cv.height - 3, 15);
    ctx.fill(); ctx.stroke();
    ctx.fillStyle = css(color);
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText(text, cv.width / 2, cv.height / 2 + 2);
    return addSprite(cv, p, 3.5 * (k || 1), true);
  }

  /* ============ 3D 设备模型（真几何体：机箱 + 端口排 + LED + 天线） ============
     连通性着色：平台 ping 得到绿(通)/红(不通)；未探测用角色色。
     链路着色（下面）：双向互测都通 = 蓝线，任一侧不通 = 红线，未测 = 灰。 */
  var NET_OK = 0x22c55e, NET_BAD = 0xff3b3b, NET_UNK = 0x94a3b8;
  function netColor(nd) {
    if (nd.reach_ok === 1) { return NET_OK; }
    if (nd.reach_ok === 0) { return NET_BAD; }
    return null;                                  /* 未探测 → 用角色色 */
  }
  function devMat(color, glow) {
    return new THREE.MeshStandardMaterial({
      color: color, metalness: 0.56, roughness: 0.33,
      emissive: new THREE.Color(color).multiplyScalar(glow === undefined ? 0.3 : glow) });
  }
  function devBox(g, w, h, d, x, y, z, color, glow) {
    var m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), devMat(color, glow));
    m.position.set(x, y, z);
    m.add(new THREE.LineSegments(new THREE.EdgesGeometry(m.geometry),
      new THREE.LineBasicMaterial({ color: 0x0a1a2b, transparent: true, opacity: 0.75 })));
    g.add(m);
    return m;
  }
  function devPorts(g, y, z, n, color, pw) {
    pw = pw || 0.26;
    var step = pw + 0.085, x0 = -(n * step) / 2 + step / 2;
    for (var i = 0; i < n; i++) { devBox(g, pw, 0.3, 0.2, x0 + i * step, y, z, color, 0.45); }
  }
  function devLeds(g, y, z, n, color) {
    for (var i = 0; i < n; i++) {
      var led = new THREE.Mesh(new THREE.SphereGeometry(0.15, 8, 8), devMat(color, 1.1));
      led.position.set(-2.35 + i * 0.45, y, z);
      g.add(led);
    }
  }
  function devAntenna(g, x, color) {
    var rod = new THREE.Mesh(new THREE.CylinderGeometry(0.07, 0.07, 2.0, 8), devMat(color, 0.45));
    rod.position.set(x, 1.4, 0); g.add(rod);
    var tip = new THREE.Mesh(new THREE.SphereGeometry(0.17, 8, 8), devMat(color, 1.2));
    tip.position.set(x, 2.45, 0); g.add(tip);
  }
  /* 按角色生成 3D 设备模型；statusColor 为连通性颜色（null 时用角色色） */
  function deviceMesh(nd, statusColor) {
    var kind = iconKind(nd.role);
    var role = roleColor(nd.role);
    var c = (statusColor === null || statusColor === undefined) ? role : statusColor;
    var g = new THREE.Group();
    var W = (kind === 'core' ? 6.6 : 5.8), H = (kind === 'core' ? 1.35 : 1.15), D = 3.2;
    if (kind === 'server') {
      var tower = devBox(g, 2.0, 3.4, 2.3, 0, 0.85, 0, c, 0.3);
      for (var s2 = 0; s2 < 4; s2++) {
        devBox(g, 1.75, 0.13, 0.12, 0, 0.18 + s2 * 0.6, 1.18, role, 0.7);
      }
      devLeds(g, -0.5, 1.18, 3, c);
    } else if (kind === 'wifi') {
      devBox(g, W * 0.72, H * 0.85, D * 0.8, 0, 0, 0, c, 0.3);
      devAntenna(g, -1.35, c);
      devAntenna(g, 1.35, c);
      devLeds(g, H * 0.35, D * 0.4 + 0.02, 3, c);
    } else if (kind === 'firewall') {
      devBox(g, W, H, D, 0, 0, 0, c, 0.32);
      devBox(g, W * 0.88, 0.24, 0.24, 0, 0.36, D / 2 + 0.03, 0xff5c68, 1.0);
      devPorts(g, -0.16, D / 2 + 0.02, 8, c);
      devLeds(g, -0.05, D / 2 + 0.02, 4, c);
    } else if (kind === 'core') {
      devBox(g, W, H, D, 0, 0, 0, c, 0.32);
      devPorts(g, 0.22, D / 2 + 0.02, 14, c);
      devPorts(g, -0.34, D / 2 + 0.02, 14, c);
      devBox(g, W * 0.94, 0.16, 0.18, 0, 0.62, D / 2 + 0.02, role, 0.6);
      devLeds(g, 0.62, -D / 2 - 0.02, 4, c);
    } else {
      /* 汇聚 / 接入 / POE / 展厅汇聚：单排口 + 角色特征 */
      devBox(g, W, H, D, 0, 0, 0, c, 0.3);
      devPorts(g, -0.12, D / 2 + 0.02, (kind === 'agg' ? 12 : 10), c);
      devLeds(g, 0.34, D / 2 + 0.02, 4, c);
      if (kind === 'agg') {
        devBox(g, 1.1, 0.55, 0.55, 0, 0.95, 0, role, 0.65);     /* 上行模块 */
      } else if (kind === 'poe') {
        devBox(g, 0.5, 0.5, 0.26, W / 2 - 0.75, 0.42, D / 2 + 0.03, 0xffd166, 1.0);
      } else if (kind === 'exhibit') {
        devBox(g, W * 0.5, 0.34, 0.16, 0, 0.45, D / 2 + 0.03, role, 0.8);
      }
    }
    /* 设备顶部状态指示（绿=可达 / 红=不可达 / 无色=未探测） */
    if (statusColor !== null && statusColor !== undefined) {
      var beacon = new THREE.Mesh(new THREE.SphereGeometry(0.34, 12, 12), devMat(statusColor, 1.4));
      beacon.position.set(0, H / 2 + 0.95, 0);
      beacon.userData.beacon = true;
      g.add(beacon);
    }
    return g;
  }

  /* ================= 布局：房间（机房/区域） -> 机柜 -> 设备 ================= */
  function roomOf(loc) {
    if (!loc) { return '未登记位置'; }
    if (loc.indexOf('服务器') >= 0) { return '服务器机房'; }
    if (loc.indexOf('A区') >= 0) { return 'A区'; }
    if (loc.indexOf('B区') >= 0) { return 'B区'; }
    if (loc.indexOf('展厅') >= 0) { return '展厅'; }
    return loc;
  }
  // 服务器三台机柜**紧挨着放在一起**（同一个机房），其余区域分开摆
  var ZONE_POS = {
    '服务器A01机柜': { x: -60, z: 0 },
    '服务器A02机柜': { x: -38, z: 0 },
    '服务器A03机柜': { x: -16, z: 0 },
    'A区-网络机柜1': { x: 34, z: -36 },
    'B区-网络机柜2': { x: 34, z: 36 },
    '展厅': { x: 92, z: 0 }
  };
  var ROOM_BOX = {};

  var locs = [];
  nodes.forEach(function (n) {
    var L = n.location || '未登记位置';
    if (locs.indexOf(L) < 0) { locs.push(L); }
  });
  // 固定顺序：服务器三柜在前，其余按预置顺序，未知位置排最后
  var PREF = ['服务器A01机柜', '服务器A02机柜', '服务器A03机柜',
              'A区-网络机柜1', 'B区-网络机柜2', '展厅'];
  locs.sort(function (a, b) {
    var ia = PREF.indexOf(a), ib = PREF.indexOf(b);
    if (ia < 0) { ia = 80 + a.charCodeAt(0); }
    if (ib < 0) { ib = 80 + b.charCodeAt(0); }
    return ia - ib;
  });
  var freeI = 0;
  locs.forEach(function (L) {
    if (!ZONE_POS[L]) {
      ZONE_POS[L] = { x: 34 + freeI * 34, z: 72 };
      freeI++;
    }
  });

  var byLoc = {};
  nodes.forEach(function (n) {
    var L = n.location || '未登记位置';
    (byLoc[L] = byLoc[L] || []).push(n);
  });

  var pos = {}, meshOf = {}, nodeOf = {}, pickables = [], labelSprites = [];
  var labLift = {};                             /* 设备名标签的行错位抬升量 */
  /* 「只看位置」用的登记表：设备名标签 / 区域底板 / 房间底板；labelsOn 与「隐藏标签」按钮共享 */
  var labelOf = {}, zoneObjs = {}, roomObjs = {}, labelsOn = true, locFilter = '';
  var autoRotSaved = null;                      /* 过滤前的自转开关，切回「全部」时还原 */

  locs.forEach(function (L) {
    var arr = byLoc[L] || [], z = ZONE_POS[L];
    var n = arr.length;
    var cols = n <= 2 ? n : (n <= 4 ? 2 : (n <= 9 ? 3 : 4));
    cols = Math.max(1, cols);
    var rows = Math.ceil(n / cols);
    var SX = 8.6, SZ = 8.2;
    arr.forEach(function (nd, k) {
      var r2 = Math.floor(k / cols), c2 = k % cols;
      pos[nd.ip] = new THREE.Vector3(
        z.x + (c2 - (cols - 1) / 2) * SX, 0, z.z + (r2 - (rows - 1) / 2) * SZ);
      /* 奇数排的标签抬高一点：俯视时前排标签不会压住后排设备 */
      labLift[nd.ip] = (r2 % 2) * 2.6;
    });
    // 机柜底板
    var pw = cols * SX + 2.0, pd = rows * SZ + 2.0;
    var pad = new THREE.Mesh(new THREE.BoxGeometry(pw, 0.55, pd),
      new THREE.MeshStandardMaterial({ color: 0x123a63, metalness: 0.3,
        roughness: 0.82, transparent: true, opacity: 0.8 }));
    pad.position.set(z.x, 0.28, z.z);
    scene.add(pad);
    var zLab = addTextLabel(L, new THREE.Vector3(z.x, 14.4, z.z), 0x9fd8ff, 1.0);
    labelSprites.push(zLab);
    zoneObjs[L] = { pad: pad, label: zLab };      /* 只看位置时把其它区域的底板与区名一起收起 */
    // 房间包围盒（用于画区域大底板 + 房间名）
    var room = roomOf(L);
    var rb = ROOM_BOX[room] || (ROOM_BOX[room] = { x0: 1e9, x1: -1e9, z0: 1e9, z1: -1e9, ls: [] });
    rb.x0 = Math.min(rb.x0, z.x - pw / 2); rb.x1 = Math.max(rb.x1, z.x + pw / 2);
    rb.z0 = Math.min(rb.z0, z.z - pd / 2); rb.z1 = Math.max(rb.z1, z.z + pd / 2);
    rb.ls.push(L);
  });

  // 房间大底板 + 房间名（服务器机房把三台机柜框在一起）
  Object.keys(ROOM_BOX).forEach(function (room) {
    var b = ROOM_BOX[room];
    var m = 4.5;
    var w = (b.x1 - b.x0) + m * 2, d = (b.z1 - b.z0) + m * 2;
    var cx = (b.x0 + b.x1) / 2, cz = (b.z0 + b.z1) / 2;
    var slab = new THREE.Mesh(new THREE.BoxGeometry(w, 0.28, d),
      new THREE.MeshStandardMaterial({ color: 0x0d2f52, metalness: 0.2,
        roughness: 0.9, transparent: true, opacity: 0.62 }));
    slab.position.set(cx, 0.1, cz);
    scene.add(slab);
    var edge = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.BoxGeometry(w, 0.28, d)),
      new THREE.LineBasicMaterial({ color: 0x2f7fb8, transparent: true, opacity: 0.7 }));
    edge.position.copy(slab.position);
    scene.add(edge);
    var tag = room;
    if (b.ls.length > 1) { tag = room + '（' + b.ls.length + ' 个机柜）'; }
    var rLab = addTextLabel(tag, new THREE.Vector3(cx, 2.2, b.z1 + m + 2.6),
      0x7fd0ff, 1.35);
    labelSprites.push(rLab);
    roomObjs[room] = { slab: slab, edge: edge, label: rLab, ls: b.ls };
  });

  /* ========== 设备：底座 + 3D 立体模型（连通性绿/红）+ 名称 ========== */
  nodes.forEach(function (nd) {
    var p0 = pos[nd.ip];
    if (!p0) { return; }
    var stCol = netColor(nd);                       /* 1 绿 / 0 红 / null 未探测 */
    var col = (stCol === null) ? roleColor(nd.role) : stCol;
    var ph = 0.7 + Math.min(2.2, (nd.access || 0) / 26);
    var ped = new THREE.Mesh(new THREE.BoxGeometry(5.4, ph, 3.6),
      new THREE.MeshStandardMaterial({ color: col, metalness: 0.45, roughness: 0.4,
        emissive: new THREE.Color(col).multiplyScalar(0.18) }));
    ped.position.set(p0.x, ph / 2 + 0.4, p0.z);
    ped.userData.ip = nd.ip;
    scene.add(ped);
    pickables.push(ped);

    var ring = new THREE.Mesh(new THREE.RingGeometry(3.6, 4.5, 32),
      new THREE.MeshBasicMaterial({ color: col, transparent: true, opacity: 0.3,
        side: THREE.DoubleSide }));
    ring.rotation.x = -Math.PI / 2;
    ring.position.set(p0.x, 0.46, p0.z);
    scene.add(ring);

    /* 真 3D 设备模型（机箱/端口排/LED/天线），整体按连通性着色 */
    var grp = deviceMesh(nd, stCol);
    grp.position.set(p0.x, ph + 1.55, p0.z);
    grp.userData.ip = nd.ip;
    grp.traverse(function (o) {
      o.userData.ip = nd.ip;
      if (o.isMesh) { pickables.push(o); }
    });
    scene.add(grp);

    var lname = shortName(nd);
    if (lname.length > 12) { lname = lname.slice(0, 11) + '…'; }
    var lb = addTextLabel(lname,
      new THREE.Vector3(p0.x, ph + 6.2 + (labLift[nd.ip] || 0), p0.z), 0xcfe7ff, 0.52);
    labelSprites.push(lb);
    labelOf[nd.ip] = lb;                          /* 供「只看位置」过滤时一起隐藏 */

    meshOf[nd.ip] = { ped: ped, group: grp, ring: ring, col: col, ph: ph,
                      netOk: nd.reach_ok };
    nodeOf[nd.ip] = nd;
  });

  /* ========== 链路：通=蓝线 / 不通=红线 / 未互测=灰线（3D 管状） ========== */
  var linkLines = [], linkOf = {};
  var LINK_UP = 0x2f9bff, LINK_DOWN = 0xff3b3b, LINK_UNK = 0x94a3b8;
  links.forEach(function (l) {
    var a = pos[l.a], b = pos[l.b];
    if (!a || !b) { return; }
    var p1 = a.clone(); p1.y = 3.0;
    var p2 = b.clone(); p2.y = 3.0;
    var mid = p1.clone().add(p2).multiplyScalar(0.5);
    mid.y += p1.distanceTo(p2) * 0.2 + 3.6;
    var curve = new THREE.QuadraticBezierCurve3(p1, mid, p2);
    var up = (l.a2b_ok === 1 && l.b2a_ok === 1);
    var bad = (l.a2b_ok === 0 || l.b2a_ok === 0);
    var color = up ? LINK_UP : (bad ? LINK_DOWN : LINK_UNK);
    var radius = up ? 0.17 : (bad ? 0.28 : 0.13);
    var tube = new THREE.Mesh(new THREE.TubeGeometry(curve, 26, radius, 8, false),
      devMat(color, bad ? 0.95 : 0.55));
    tube.material.transparent = true;
    tube.material.opacity = up ? 0.92 : (bad ? 1.0 : 0.5);
    tube.userData = { a: l.a, b: l.b, baseColor: color, baseOpacity: tube.material.opacity };
    scene.add(tube);
    linkLines.push(tube);
    (linkOf[l.a] = linkOf[l.a] || []).push(tube);
    (linkOf[l.b] = linkOf[l.b] || []).push(tube);
  });

  /* ================= 交互 ================= */
  var ray = new THREE.Raycaster(), mouse = new THREE.Vector2(), hovered = null, selected = null;
  var tip = document.getElementById('tip3d'), info = document.getElementById('info3d');
  var dom = renderer.domElement;

  dom.addEventListener('pointermove', function (e) {
    var r = dom.getBoundingClientRect();
    mouse.x = ((e.clientX - r.left) / r.width) * 2 - 1;
    mouse.y = -((e.clientY - r.top) / r.height) * 2 + 1;
    if (tip) {
      tip.style.left = (e.clientX - r.left + 14) + 'px';
      tip.style.top = (e.clientY - r.top + 12) + 'px';
    }
  });
  dom.addEventListener('pointerleave', function () { if (tip) { tip.style.display = 'none'; } });
  dom.addEventListener('click', function () { select(hovered || null); });
  dom.addEventListener('dblclick', function () {
    if (!hovered) { return; }
    var nd = nodeOf[hovered];
    if (nd && isSwitch(nd)) { window.location.href = '/switch/' + nd.id; }
  });

  function setActive(ip, on) {
    var m = meshOf[ip];
    if (!m) { return; }
    m.ring.material.opacity = on ? 0.75 : 0.3;
    m.ped.scale.setScalar(on ? 1.08 : 1);
    m.ped.material.emissive.setHex(new THREE.Color(m.col).multiplyScalar(on ? 0.9 : 0.18).getHex());
    if (m.group) { m.group.scale.setScalar(on ? 1.18 : 1); }
  }

  /* 悬停/选中时只做「聚焦」：不改链路本身颜色（蓝=通、红=不通要一直看得见） */
  function focusLinks(ip) {
    linkLines.forEach(function (ln) {
      var hit = ip && (ln.userData.a === ip || ln.userData.b === ip);
      ln.material.opacity = ip ? (hit ? 1 : 0.07) : ln.userData.baseOpacity;
      ln.material.emissive.setHex(new THREE.Color(ln.userData.baseColor)
        .multiplyScalar(hit ? 1.1 : 0.55).getHex());
    });
  }

  var freshAt = {}, freshCache = {};
  function esc(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function statusPill(st) {
    var m = { ok: ['ok', '正常'], warn: ['warn', '预警'], bad: ['bad', '异常'],
              offline: ['bad', '离线'] };
    var v = m[st];
    return v ? '<span class="pill ' + v[0] + '">' + v[1] + '</span>'
             : '<span class="pill unk">未上报状态</span>';
  }
  function renderTip(ip) {
    if (!tip) { return; }
    var nd = nodeOf[ip] || {};
    tip.innerHTML = '<b>' + esc(shortName(nd)) + '</b>'
      + '<div class="muted">' + esc(nd.role || '') + ' · ' + esc(nd.model || '') + '</div>'
      + '<div class="muted mono">' + esc(ip) + '</div>'
      + '<div>📍 ' + esc(nd.location || '-') + '</div>'
      + '<div class="muted">MAC 表项 ' + (nd.fdb || 0) + ' · 末端口下挂 ' + (nd.access || 0) + '</div>'
      + '<div>' + (nd.reach_ok === 1 ? '<span class="pill ok">连通</span>'
            : (nd.reach_ok === 0 ? '<span class="pill bad">连不通</span>'
               : '<span class="pill unk">未探测</span>'))
      + (nd.reach_ms ? ' <span class="muted">' + nd.reach_ms + ' ms</span>' : '') + '</div>'
      + '<div class="muted" style="font-size:11.5px">点击看详情（与数据库现况核对）</div>';
    tip.style.display = 'block';
  }
  /* 预存数据已经在画面上；再异步要一次「数据库现况」做比对，30 秒内不重复请求 */
  function ensureNodeFresh(ip, cb) {
    var now = Date.now();
    if (freshAt[ip] && now - freshAt[ip] < 30000) {
      if (cb) { cb(freshCache[ip] || null); }
      return;
    }
    freshAt[ip] = now;
    fetch('/api/topo/node?ip=' + encodeURIComponent(ip))
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.ok) { if (cb) { cb(null); } return; }
        if (d.node) { nodeOf[ip] = d.node; }
        freshCache[ip] = d;
        if (hovered === ip) { renderTip(ip); }
        if (cb) { cb(d); }
      })
      .catch(function () { if (cb) { cb(null); } });
  }
  function renderInfo(ip, fresh) {
    if (!info) { return; }
    var nd = nodeOf[ip] || {};
    fresh = fresh || {};
    var live = fresh.live || {};
    var up = {};
    (fresh.changed || []).forEach(function (c) { up[c.field] = 1; });
    function row(label, key, html) {
      return '<tr' + (up[key] ? ' class="upd"' : '') + '><td>' + label + '</td><td>' + html
        + (up[key] ? ' <span class="pill upd">已同步</span>' : '') + '</td></tr>';
    }
    var peers = [];
    linkLines.forEach(function (ln) {
      if (ln.userData.a !== ip && ln.userData.b !== ip) { return; }
      var o = ln.userData.a === ip ? ln.userData.b : ln.userData.a;
      var rec = null;
      for (var i2 = 0; i2 < links.length; i2++) {
        if (links[i2].a === ln.userData.a && links[i2].b === ln.userData.b) { rec = links[i2]; break; }
      }
      rec = rec || {};
      var port = (ln.userData.a === ip) ? rec.a_port : rec.b_port;
      var op = (ln.userData.a === ip) ? rec.b_port : rec.a_port;
      var on = nodeOf[o] || {};
      /* 双向互测结论（通=蓝 / 不通=红） */
      var lk = 'up', myMs, otherMs;
      if (rec.a2b_ok === null || rec.b2a_ok === null) { lk = 'unk'; }
      else if (!(rec.a2b_ok === 1 && rec.b2a_ok === 1)) { lk = 'down'; }
      if (ln.userData.a === ip) { myMs = rec.a2b_ms; otherMs = rec.b2a_ms; }
      else { myMs = rec.b2a_ms; otherMs = rec.a2b_ms; }
      var lkPill = (lk === 'up') ? '<span class="pill ok">链路通</span>'
        : (lk === 'down' ? '<span class="pill bad">链路不通</span>'
           : '<span class="pill unk">未互测</span>');
      peers.push('<div class="peer"><b>' + (on.ip ? esc(shortName(on)) : esc(o)) + '</b>'
        + ' <span class="muted mono">' + esc(o) + '</span> ' + lkPill
        + '<div class="muted mono" style="font-size:11.5px">本端 ' + esc(port || '-')
        + ' ↔ 对端 ' + esc(op || '-')
        + (myMs !== null && myMs !== undefined ? ' ｜ 我→他 ' + myMs + 'ms' : '')
        + (otherMs !== null && otherMs !== undefined ? '，他→我 ' + otherMs + 'ms' : '')
        + '</div>'
        + (rec.tested_at ? '<div class="muted" style="font-size:11px">互测于 '
           + esc(rec.tested_at) + (rec.test_detail ? '（' + esc(rec.test_detail) + '）' : '')
           + '</div>' : '')
        + '</div>');
    });
    var btns = '<a class="btn-sm" href="/device/' + (nd.id || '') + '">设备详情</a>';
    if (isSwitch(nd)) {
      btns += '<a class="btn-sm" href="/switch/' + (nd.id || '') + '">🔌 3D 端口面板</a>';
    }
    var foot;
    if (fresh.checked_at) {
      var ch = fresh.changed || [];
      foot = '<div class="freshbar">🔄 已与数据库核对（' + esc(fresh.checked_at) + '）：'
        + (ch.length
            ? '更新 ' + ch.length + ' 项、预存数据已同步 —— '
              + ch.map(function (c) {
                  return esc(c.field_cn) + ' <span class="muted">' + esc(c.old || '空')
                    + ' →</span> ' + esc(c.new || '空');
                }).join('；')
            : '无变化')
        + '</div>';
    } else {
      foot = '<div class="freshbar">已显示<b>预存数据</b>，正在与数据库核对…</div>';
    }
    info.innerHTML = '<div class="hd"><b>' + esc(shortName(nd)) + '</b>'
      + '<span class="pill unk">' + esc(nd.role || '-') + '</span>' + btns + '</div>'
      + '<table class="kv">'
      + '<tr><td>管理 IP</td><td class="mono">' + esc(ip) + '</td></tr>'
      + row('状态', 'status', statusPill(live.status)
            + (live.message ? ' <span class="muted">' + esc(live.message) + '</span>' : '')
            + (fresh.missing ? ' <span class="pill bad">台账已删除</span>' : ''))
      + row('名称', 'name', esc(nd.name || '-'))
      + row('位置', 'location', '📍 ' + esc(nd.location || '-'))
      + row('型号', 'model', esc(nd.model || '-'))
      + row('端口规格', 'ports', esc(nd.ports || '-'))
      + '<tr><td>连通性</td><td>' + (nd.reach_ok === 1
            ? '<span class="pill ok">可达</span>'
              + (nd.reach_ms ? ' <span class="muted">' + nd.reach_ms + ' ms</span>' : '')
            : (nd.reach_ok === 0
               ? '<span class="pill bad">连不通（ping 无响应）</span>'
               : '<span class="pill unk">未探测</span>'))
      + (nd.reach_at ? ' <span class="muted">' + esc(nd.reach_at) + '</span>' : '')
      + '</td></tr>' + '<tr><td>链路互测</td><td id="lnkstat">统计中…</td></tr>' 
      + '<tr><td>MAC 表项</td><td>' + (nd.fdb || 0) + ' 条（末端口下挂 '
      + (nd.access || 0) + '）</td></tr>'
      + '</table>' + foot
      + '<div class="sub">直连设备（' + peers.length + '）</div>'
      + (peers.join('') || '<div class="muted">未采集到 LLDP 邻居</div>')
      + (isSwitch(nd) ? '<div class="muted" style="margin-top:8px;font-size:11.5px">'
          + '提示：双击该设备可直接打开 3D 端口面板</div>' : '');
    info.style.display = 'block';
    var lkEl = document.getElementById('lnkstat');
    if (lkEl) {
      var my = { up: 0, down: 0, unk: 0 };
      links.forEach(function (l) {
        if (l.a !== ip && l.b !== ip) { return; }
        if (l.a2b_ok === null || l.b2a_ok === null) { my.unk++; }
        else if (l.a2b_ok === 1 && l.b2a_ok === 1) { my.up++; }
        else { my.down++; }
      });
      lkEl.innerHTML = '<span class="pill ok">通 ' + my.up + '</span>'
        + (my.down ? ' <span class="pill bad">不通 ' + my.down + '</span>' : '')
        + (my.unk ? ' <span class="pill unk">未测 ' + my.unk + '</span>' : '');
    }
  }
  function select(ip) {
    if (selected && selected !== ip) { setActive(selected, false); }
    selected = ip;
    if (ip) { setActive(ip, true); }
    focusLinks(ip);
    if (!info) { return; }
    if (!ip) { info.style.display = 'none'; return; }
    renderInfo(ip, null);                                        /* ① 预存数据先渲染（秒开） */
    ensureNodeFresh(ip, function (d) { renderInfo(ip, d || {}); });  /* ② 再与数据库比对 */
  }

  /* ================= 控件 ================= */
  var btnRot = document.getElementById('btnrot');
  if (btnRot) {
    btnRot.onclick = function () {
      controls.autoRotate = !controls.autoRotate;
      /* 过滤状态下用户手动改了自转，就以他的选择为准（切回「全部」时还原这个值） */
      if (locFilter) { autoRotSaved = controls.autoRotate; }
      syncRotBtn();
    };
  }
  function syncRotBtn() {
    if (btnRot) {
      btnRot.textContent = controls.autoRotate ? '⏸ 停止旋转' : '▶ 自动旋转';
    }
  }
  var btnReset = document.getElementById('btnreset');
  if (btnReset) {
    btnReset.onclick = function () {
      if (selLoc) { selLoc.value = ''; }
      applyLocFilter('');                          /* 先清过滤（内含复位相机） */
      camera.position.set(2, 66, 114);
      controls.target.set(-8, 4, 0);
      select(null);
    };
  }
  var btnLab = document.getElementById('btnlab');
  if (btnLab) {
    btnLab.onclick = function () {
      labelsOn = !labelsOn;
      labelSprites.forEach(function (s) { s.visible = labelsOn; });
      applyLocFilter(locFilter);                   /* 再按当前过滤重算，保持两状态一致 */
      btnLab.textContent = labelsOn ? '🏷 隐藏标签' : '🏷 显示标签';
    };
  }
  var selLoc = document.getElementById('selloc');
  if (selLoc) {
    locs.forEach(function (L) {
      var o = document.createElement('option');
      o.value = L;
      o.textContent = L + '（' + ((byLoc[L] || []).length) + ' 台）';
      selLoc.appendChild(o);
    });
    selLoc.onchange = function () { applyLocFilter(selLoc.value); };
  }

  /* 元素是否真的可见。Three.js 的射线拾取不检查父级可见性，
     过滤后必须自己沿父链判断，否则被隐藏区域的设备仍会被悬停命中。 */
  function effVisible(o) {
    var q = o;
    while (q) {
      if (q.visible === false) { return false; }
      q = q.parent;
    }
    return true;
  }

  /* 「只看位置」：只留所选区域的设备 / 链路 / 底板，并把视角对准该区域。
     ⚠ 设备 3D 模型的字段是 meshOf[ip].group；早期版本用的 .icon（平面贴图）已不存在 ——
     这里原来写的是 m.icon 的 visible 赋值，会抛 TypeError 中断整个 onchange，
     表现就是「选了位置但画面毫无变化」。 */
  function applyLocFilter(v) {
    locFilter = v || '';
    var minX = 1e9, maxX = -1e9, minZ = 1e9, maxZ = -1e9;
    nodes.forEach(function (nd) {
      var m = meshOf[nd.ip];
      if (!m) { return; }
      var L = nd.location || '未登记位置';
      var on = !locFilter || L === locFilter;
      if (on) {
        var pt = pos[nd.ip];
        if (pt) {
          minX = Math.min(minX, pt.x); maxX = Math.max(maxX, pt.x);
          minZ = Math.min(minZ, pt.z); maxZ = Math.max(maxZ, pt.z);
        }
      }
      m.ped.visible = on;
      if (m.group) { m.group.visible = on; }
      m.ring.visible = on;
      if (labelOf[nd.ip]) { labelOf[nd.ip].visible = on && labelsOn; }
    });
    linkLines.forEach(function (ln) {
      var na = nodeOf[ln.userData.a] || {}, nb = nodeOf[ln.userData.b] || {};
      ln.visible = !locFilter
        || ((na.location || '未登记位置') === locFilter
            && (nb.location || '未登记位置') === locFilter);
    });
    Object.keys(zoneObjs).forEach(function (L) {
      var zo = zoneObjs[L] || {};
      var onL = (!locFilter || L === locFilter);
      if (zo.pad) { zo.pad.visible = onL; }
      if (zo.label) { zo.label.visible = onL && labelsOn; }
    });
    Object.keys(roomObjs).forEach(function (room) {
      var ro = roomObjs[room] || {};
      var onR = (!locFilter || (ro.ls || []).indexOf(locFilter) >= 0);
      if (ro.slab) { ro.slab.visible = onR; }
      if (ro.edge) { ro.edge.visible = onR; }
      if (ro.label) { ro.label.visible = onR && labelsOn; }
    });
    if (selected) {
      var ms = meshOf[selected];
      if (ms && !ms.ped.visible) { select(null); }
    }
    if (!locFilter) {            /* 回到「全部」：视角复位 + 还原过滤前的自转设置 */
      camera.position.set(2, 66, 114);
      controls.target.set(-8, 4, 0);
      if (autoRotSaved !== null) {
        controls.autoRotate = autoRotSaved;
        autoRotSaved = null;
      }
      syncRotBtn();
      controls.update();
      return;
    }
    if (autoRotSaved === null) { autoRotSaved = controls.autoRotate; }
    controls.autoRotate = false;                 /* 只看一个区域时不转，方便看 */
    syncRotBtn();
    var cx = (minX + maxX) / 2, cz = (minZ + maxZ) / 2;
    var rx = (maxX - minX) / 2 + 14, rz = (maxZ - minZ) / 2 + 14;
    var dist = Math.max(rx, rz) * 2.3 + 26;
    camera.position.set(cx, dist * 0.6, cz + dist * 0.85);
    controls.target.set(cx, 4, cz);
    controls.update();
  }

  window.addEventListener('resize', function () {
    camera.aspect = W() / H();
    camera.updateProjectionMatrix();
    renderer.setSize(W(), H());
  });

  function tick() {
    requestAnimationFrame(tick);
    controls.update();
    ray.setFromCamera(mouse, camera);
    var list = pickables.filter(effVisible);
    var hits = ray.intersectObjects(list, false);
    var ip = hits.length ? hits[0].object.userData.ip : null;
    if (ip !== hovered) {
      if (hovered && hovered !== selected) { setActive(hovered, false); }
      hovered = ip;
      if (hovered && hovered !== selected) { setActive(hovered, true); }
      if (hovered) {
        renderTip(hovered);          /* 先用预存数据展示，零延迟 */
        ensureNodeFresh(hovered);    /* 再异步与数据库核对，有差异就地更新 */
      } else if (tip) {
        tip.style.display = 'none';
      }
    }
    renderer.render(scene, camera);
  }
  tick();
})();
"""


# 图表悬停读数：鼠标移到曲线上 → 显示该时间点的具体数值
CHART_HOVER_JS = r"""
(function () {
  function fmtTime(ts) {
    var d = new Date(ts * 1000);
    function p(n) { return (n < 10 ? '0' : '') + n; }
    var day = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
    var hm = p(d.getHours()) + ':' + p(d.getMinutes());
    return day + ' ' + hm;
  }
  function fmtVal(v) {
    if (v === null || v === undefined) return '-';
    if (Math.abs(v - Math.round(v)) < 0.001) return String(Math.round(v));
    return v.toFixed(2);
  }
  function bind(wrap) {
    var raw = wrap.getAttribute('data-chart');
    if (!raw) return;
    var cfg;
    try { cfg = JSON.parse(raw); } catch (e) { return; }
    var svg = wrap.querySelector('svg.chart');
    var tip = wrap.querySelector('.ctip');
    if (!svg || !tip || !cfg.ts || !cfg.ts.length) return;

    var hair = svg.querySelector('.cxline');
    var dots = svg.querySelectorAll('.cdot');
    var W = 760, PAD_L = cfg.pad_l, PW = cfg.w, N = cfg.n;

    function idxFromEvent(ev) {
      var r = svg.getBoundingClientRect();
      if (!r.width) return -1;
      // viewBox 宽度 760，按显示宽度换算回图表坐标
      var x = (ev.clientX - r.left) / r.width * W;
      var frac = (x - PAD_L) / PW;
      if (frac < -0.02 || frac > 1.02) return -1;
      var i = Math.round(frac * (N - 1));
      if (i < 0) i = 0;
      if (i > N - 1) i = N - 1;
      return i;
    }
    function show(ev) {
      var i = idxFromEvent(ev);
      if (i < 0) { hide(); return; }
      var step = PW / (N - 1 || 1);
      var cx = PAD_L + i * step;
      if (hair) {
        hair.setAttribute('x1', cx);
        hair.setAttribute('x2', cx);
        hair.setAttribute('opacity', '0.9');
      }
      var html = '<div class="ct">' + fmtTime(cfg.ts[i]) + '</div>';
      for (var s = 0; s < cfg.series.length; s++) {
        var se = cfg.series[s];
        var v = se.v[i];
        if (v === undefined) continue;
        html += '<div><i style="display:inline-block;width:8px;height:8px;border-radius:2px;'
             + 'background:' + se.color + ';margin-right:5px"></i>'
             + se.name + ' <b>' + fmtVal(v) + '</b></div>';
        // y 坐标服务端已算好（与曲线同一套换算）→ 落点精确落在曲线上
        var dot = dots[s];
        if (dot && se.y && se.y[i] !== undefined) {
          dot.setAttribute('cx', cx);
          dot.setAttribute('cy', se.y[i]);
          dot.setAttribute('opacity', '1');
        }
      }
      tip.innerHTML = html;
      tip.style.opacity = '1';
      // 提示框跟随鼠标，靠近右边缘时改为显示在左侧
      var wr = wrap.getBoundingClientRect();
      var tw = tip.offsetWidth, th = tip.offsetHeight;
      var left = (ev.clientX - wr.left) + 14;
      if (left + tw > wr.width) left = (ev.clientX - wr.left) - tw - 14;
      if (left < 0) left = 0;
      var top = (ev.clientY - wr.top) - th - 12;
      if (top < 0) top = (ev.clientY - wr.top) + 16;
      tip.style.left = left + 'px';
      tip.style.top = top + 'px';
    }
    function hide() {
      tip.style.opacity = '0';
      if (hair) hair.setAttribute('opacity', '0');
      for (var s = 0; s < dots.length; s++) dots[s].setAttribute('opacity', '0');
    }
    svg.addEventListener('mousemove', show);
    svg.addEventListener('mouseleave', hide);
    svg.addEventListener('touchstart', function (ev) {
      if (ev.touches && ev.touches.length) show(ev.touches[0]);
    }, { passive: true });
    svg.addEventListener('touchmove', function (ev) {
      if (ev.touches && ev.touches.length) show(ev.touches[0]);
    }, { passive: true });
    svg.addEventListener('touchend', hide);
  }
  function init() {
    document.querySelectorAll('.chartwrap[data-chart]').forEach(bind);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
"""


# 3D 端口面板：预存数据先渲染，再与设备实时比对、只同步有差异的端口
SW_PORT_JS = r"""
(function () {
  var el = document.getElementById('swports');
  if (!el) { return; }
  var DID = window.SW_PORT_DID;
  var PRE = window.SWPORTS || { ports: [], scanned_at: '' };
  var bar = document.getElementById('swportinfo');
  var defBar = '拖拽面板可旋转视角 · 悬停端口看详情';
  function escp(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function spd(p) {
    if (!p.speed) { return '?'; }
    return p.speed >= 1000 ? (p.speed / 1000) + 'G' : p.speed + 'M';
  }
  function portTip(p) {
    var t = p.name + '\n状态: ' + (p.oper == 1 ? 'UP' : 'DOWN')
      + (p.admin == 2 ? ' (管理关闭)' : '') + '\n速率: ' + spd(p);
    if (p.descr && p.descr !== p.name) { t += '\n描述: ' + p.descr; }
    if (p.alias) { t += '\n备注: ' + p.alias; }
    return t;
  }
  function render(ports, chg) {
    ports = (ports || []).filter(function (p) {
      return p.name && !/^NULL|^Vlan|^Loop/i.test(p.name);
    });
    ports.sort(function (a, b) { return a.idx - b.idx; });
    var per = 12, html = '';
    for (var i = 0; i < ports.length; i += per) {
      html += '<div class="swrow" style="grid-template-columns:repeat(' + per + ',1fr)">';
      ports.slice(i, i + per).forEach(function (p) {
        var cls = 'port ' + (p.admin == 2 ? 'admdown' : (p.oper == 1 ? 'up' : 'down'));
        if (chg && chg[p.idx]) { cls += ' upd'; }
        var tip = escp(portTip(p));
        html += '<div class="' + cls + '" title="' + tip + '"><b>'
          + escp((String(p.name).match(/\d+/g) || ['?']).pop()) + '</b><i></i>'
          + '<span class="tip">' + tip + '</span></div>';
      });
      html += '</div>';
    }
    el.innerHTML = html || '<div class="empty">设备未上报物理端口</div>';
  }
  /* ① 预存数据先渲染 —— 页面秒开，不再等 6 次 SNMP walk */
  render(PRE.ports, null);
  if (bar) {
    bar.innerHTML = (PRE.ports && PRE.ports.length)
      ? ('已显示<b>预存端口数据</b>（' + escp(PRE.scanned_at || '-') + '，共 '
         + PRE.ports.length + ' 口），正在读取设备实时状态…')
      : '正在采集端口状态…';
  }
  /* ② 再取一次设备实时数据：只把有差异的端口标出来并回写预存 */
  function refresh() {
    fetch('/api/switch/' + DID + '/ports')
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) {
          if (!(PRE.ports || []).length) {
            el.innerHTML = '<div class="empty">' + escp(d.message || 'SNMP 采集失败') + '</div>';
          }
          if (bar) { bar.innerHTML = '⚠ 读取设备失败：' + escp(d.message || '') + '（上方为预存数据）'; }
          return;
        }
        var chg = {};
        (d.changed || []).forEach(function (c) { (chg[c.idx] = chg[c.idx] || []).push(c.field_cn || c.field); });
        render(d.ports, chg);
        if (bar) {
          var n = (d.changed || []).length;
          var err = (d.scan_stat && d.scan_stat.error) ? String(d.scan_stat.error) : '';
          bar.innerHTML = (err ? '⚠ 预存写入失败：' + escp(err) + ' · ' : '✅ ')
            + '已与设备核对（' + escp(d.checked_at || '') + '）：'
            + (n ? '<b>' + n + '</b> 个端口变化、已同步预存 — '
                + escp((d.changed || []).slice(0, 3).map(function (c) {
                    return '#' + c.idx + ' ' + (c.field_cn || c.field) + ' ' + c.old + '→' + c.new;
                  }).join('；'))
              : '无变化')
            + ' · 共 ' + d.ports.length + ' 口 · ' + defBar;
        }
      })
      .catch(function (e) {
        if (bar) { bar.innerHTML = '⚠ 请求异常：' + escp(e) + '（上方为预存数据）'; }
      });
  }
  refresh();
  var btn = document.getElementById('swportreload');
  if (btn) {
    btn.onclick = function () {
      btn.disabled = true;
      refresh();
      setTimeout(function () { btn.disabled = false; }, 2000);
    };
  }
})();
"""


# Nginx 服务操作（语法校验 / 重载 / 重启）的按钮脚本
NGINX_OP_JS = r"""
function ngOp(op) {
  var box = document.getElementById('ngout');
  if (!box) { box = document.body.appendChild(document.createElement('pre')); box.id = 'ngout'; }
  if (op === 'restart') {
    if (!confirm('确认【重启】Nginx？\n· 会先执行 nginx -t 校验，不通过则自动取消\n· 停止并重新启动服务，期间约 1~3 秒不可访问\n· 若你正通过本机 nginx 反代访问平台，页面可能短暂报错，稍后刷新即可')) return false;
  } else if (op === 'reload') {
    if (!confirm('确认【重载】Nginx 配置？\n（先执行 nginx -t，失败会自动取消，不会影响正在运行的站点）')) return false;
  }
  box.style.display = 'block';
  box.textContent = '执行中…（' + op + '）';
  fetch('/nginx/op', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ op: op })
  }).then(function (r) { return r.json(); }).then(function (d) {
    box.textContent = (d.ok ? '✅ ' : '❌ ') + (d.message || '');
  }).catch(function (e) {
    box.textContent = '⚠️ 请求中断（' + e + '）\n如果刚执行的是「重启」，操作很可能已成功——请刷新页面，'
      + '查看下方「运行状态与日志」里的进程与监听端口。';
  });
  return false;
}
"""


# 可内联修改「名称」的页面域（有该域修改权限的账号可用）
NAME_EDITABLE_DOMAINS = ("server",)

NAME_EDIT_JS = """
function nmEdit(did, el) {
  var td = el.parentNode;
  var cur = el.getAttribute('data-name') || '';
  var box = document.createElement('span');
  box.className = 'nmbox';
  var ipt = document.createElement('input');
  ipt.className = 'nmin';
  ipt.value = cur;
  ipt.maxLength = 120;
  var ok = document.createElement('button');
  ok.className = 'btn-sm';
  ok.textContent = '保存';
  ok.onclick = function () { nmSave(did, ipt, ok); };
  var no = document.createElement('button');
  no.className = 'btn-sm';
  no.textContent = '取消';
  no.onclick = function () { location.reload(); };
  box.appendChild(ipt); box.appendChild(ok); box.appendChild(no);
  td.innerHTML = '';
  td.appendChild(box);
  ipt.focus(); ipt.select();
}
function nmSave(did, ipt, btn) {
  var v = (ipt.value || '').trim();
  if (!v) { alert('名称不能为空'); return; }
  btn.disabled = true; btn.textContent = '保存中…';
  fetch('/api/device/' + did + '/rename', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: v })
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.ok) { location.reload(); return; }
    alert(d.message || '保存失败');
    btn.disabled = false; btn.textContent = '保存';
  }).catch(function (e) {
    alert('网络错误：' + e);
    btn.disabled = false; btn.textContent = '保存';
  });
}
"""


@app.route("/domain/<dom>")
@login_required
def domain_view(dom):
    if dom not in DOMAIN_CN:
        abort(404)
    if not can_read(dom):
        flash("该页面需要「%s」的查看权限，请联系管理员分配" % PERM_CN.get(dom, dom))
        return redirect(url_for("home"))
    devs = q("""SELECT d.*, s.status, s.status_text, s.metrics_json, s.last_seen
                FROM device d LEFT JOIN device_status s ON s.device_id=d.id
                WHERE d.domain=%s ORDER BY d.enabled DESC, d.sort_order, d.id""", (dom,))
    can_edit_name = can_write(dom) and dom in NAME_EDITABLE_DOMAINS
    rows = []
    # 交换机「7 天存活率」：一条 GROUP BY 取全部设备，避免逐设备查库
    alive_map = {}
    if dom == "switch":
        for r in q("""SELECT device_id, COUNT(*) n, AVG(value) avg_v
                      FROM metric_history WHERE metric='alive'
                      AND ts >= NOW() - INTERVAL %s DAY GROUP BY device_id""", (retention_days(),)):
            n = int(r["n"] or 0)
            if n:
                alive_map[int(r["device_id"])] = (
                    round(float(r["avg_v"] or 0) * 100, 3), n)
    for d in devs:
        st = d["status"] or "unknown"
        m = {}
        try:
            m = json.loads(d["metrics_json"]) if d["metrics_json"] else {}
        except Exception:
            m = {}
        hist = q("""SELECT value FROM metric_history WHERE device_id=%s AND metric='cpu'
                    AND ts >= NOW() - INTERVAL 1 DAY ORDER BY ts""", (d["id"],))
        spark = sparkline([h["value"] for h in hist]) if hist else '<span class="muted">-</span>'
        n_met = 8 if dom == "server" else 4      # 服务器检测项多（风扇/电源模块/内存等），多展示
        met_items = list(m.items())[:n_met]
        # 交换机：关键指标最前面加「7 天存活率」（用户明确要求在关键指标里显示）
        if dom == "switch":
            ar = alive_map.get(int(d["id"]))
            if ar:
                rate, ns = ar
                cls = "ok" if rate >= 99.9 else ("warn" if rate >= 99 else "bad")
                met_items.insert(0, ("7天存活率", f'<span class="pill {cls}">{rate:.2f}%</span>'))
        mtxt = " · ".join((f"{_e(k)} {v}" if k == "7天存活率" else f"{_e(k)} {_e(v)}")
                          for k, v in met_items)
        # 展厅大屏且有修改权限：操作列加 VNC 直连
        vbtn = ""
        if dom == "exhibition" and can_write("exhibition") and (d.get("host") or "").strip():
            vbtn = (f"<a class='btn-sm' href='/vnc/{d['id']}' target='_blank' "
                    f"title=\"在新标签页打开该屏的网页 VNC 控制台\">VNC 直连</a> ")
        # 交换机：操作列加 3D 端口面板 / 命令行入口
        if dom == "switch":
            vbtn += (f"<a class='btn-sm' href='/switch/{d['id']}' "
                     f"title='3D 端口面板与命令行配置'>3D 端口</a> ")        # 服务器：操作列加「管理口」跳转（仅可修改账号/管理员可见，只读账号不显示）
        # BMC/iDRAC/iLO/iBMC 默认 https:443；d.host 即带外管理 IP（name 是业务 IP）。
        if dom == "server" and can_write("server") and (d.get("host") or "").strip():
            _bmc = str(d["host"]).strip()
            vbtn += (f"<a class='btn-sm' href='/bmc/{d['id']}/' target='_blank' "
                     f"rel='noopener noreferrer' "
                     f"title='新标签页打开该服务器 BMC 管理口（{_e(_bmc)}），"
                     f"平台已代登录，无需再输 BMC 账号密码；仅服务器可修改权限可见'>"
                     f"🖥️ 管理口</a> ")
        # 交换机 / 服务器：操作列加「手工重连」（需该域修改权限）
        if dom in ("switch", "server") and can_write(dom):
            _what = {"switch": "ping + SNMP 探测",
                     "server": "ping + Redfish(443) 探测",
                     "ac": "让 ac-monitor 立刻重拉一次上报数据"}[dom]
            vbtn += (f"<button class='btn-sm btn-recon' data-id='{d['id']}' "
                     f"title='立即做一次{_what}；连上则清除离线告警'>🔌 重连</button> ")
        loc_td = ""
        if dom == "switch":
            loc = (d.get("location") or "").strip()
            loc_td = ("<td class='muted'>📍 %s</td>" % _e(loc) if loc
                      else "<td class='muted'><span class='pill unk'>未登记</span></td>")
        rows.append(
            f"<tr><td>{_name_cell(d, can_edit_name)}</td>"
            f"<td class='muted'>{_e(d['host'])}</td><td class='muted'>{_e(d['role'])}</td>"
            f"{loc_td}"
            f"<td><span class='pill {STATUS_CLS.get(st,'unk')}'>{STATUS_CN.get(st,st)}</span></td>"
            f"<td class='muted'>{_e(d['status_text'])}</td><td class='muted'>{mtxt}</td>"
            f"<td>{spark}</td>"
            f"<td class='muted'>{d['last_seen'].strftime('%m-%d %H:%M') if d['last_seen'] else '-'}</td>"
            f"<td><div class='act'>{vbtn}<a href='/device/{d['id']}'>详情</a></div></td></tr>")
    if dom == "exhibition":
        shots_btn = ("<a class='btn-sm' href='/shots' "
                     "title='查看采集机上传的异常屏截图与每轮总览图'>📸 截图库</a> ")
    elif dom == "switch":
        shots_btn = ("<a class='btn-sm' href='/arp' "
                     "title='交换机 ARP 表 + 防火墙对外流量 TOP 排名'>📡 ARP / 对外流量</a> "
                     "<a class='btn-sm' href='/topo' "
                     "title='按物理位置分区的 3D 网络拓扑'>🧭 3D 拓扑</a> ")
    else:
        shots_btn = ""
    _hint_tail = ("拖动表头右缘可调整列宽，布局自动记忆。" + shots_btn
                  + ("<br>👌 钉钉里点过「确认无异常」的屏，状态会同步为「已确认」（绿色），"
                     "确认有效期内该屏不再重复告警，到期或画面恢复正常后自动回到实际状态。"
                     if dom == "exhibition" else ""))
    if dom == "exhibition":
        _ack_cleanup()
    if dom == "exhibition" and can_write("exhibition"):
        vnc_hint = ("<div class='hintbox'>🖥️ 每台屏幕操作列的 <b>VNC 直连</b> 可在浏览器里"
                    "直接查看并控制该屏（需展厅大屏修改权限；会话令牌 2 小时有效）。"
                    + _hint_tail + "</div>")
    elif dom == "server" and can_write("server"):
        vnc_hint = ("<div class='hintbox'>🖥️ 每台服务器操作列的 <b>管理口</b> 可在新标签页"
                    "直接打开该服务器 BMC/iDRAC/iLO 带外管理页面，<b>平台已代登录，无需再输 BMC 账号密码</b>；"
                    "该按钮仅服务器可修改权限账号和管理员可见，只读账号不显示、也无法访问代理。"
                    + _hint_tail + "</div>")
    else:
        vnc_hint = ("<div class='hintbox'>" + _hint_tail + "</div>")
    shots_h2 = ('<a class="btn-sm" href="/shots" style="margin-left:10px">📸 截图库</a>'
                if dom == "exhibition" else "")
    name_js = ("<script>" + NAME_EDIT_JS + "</script>") if can_edit_name else ""
    loc_th = ('<th style="width:11%">位置</th>' if dom == "switch" else "")
    body = (f"<h2>{DOMAIN_ICON[dom]} {DOMAIN_CN[dom]}（{len(devs)} 个对象）{shots_h2}</h2>{vnc_hint}"
            f"""
    <table><thead><tr>
      <th style="width:14%">名称</th>
      <th style="width:9%">地址</th>
      <th style="width:9%">角色/型号</th>
      <th style="width:7%">状态</th>
      {loc_th}
      <th style="width:14%">说明</th>
      <th style="width:15%">关键指标</th>
      <th style="width:8%">CPU 24h</th>
      <th style="width:10%">最近采集</th>
      <th>操作</th></tr></thead>
    <tbody>{''.join(rows) or "<tr><td colspan=%d class='muted'>暂无设备，等待采集器入库</td></tr>" % (10 if dom == "switch" else 9)}</tbody></table>""")
    body += name_js
    if dom in ("switch", "server") and can_write(dom):
        body += RECON_JS
    return page(DOMAIN_CN[dom], body, dom)


@app.route("/bmc/<int:did>/", defaults={"sub": ""})
@app.route("/bmc/<int:did>/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
@login_required
def bmc_proxy(did, sub):
    """BMC 管理口同源免密代理（仅服务器可修改权限 / 管理员）。

    浏览器访问 /bmc/<id>/... → 平台用 bmc.json 凭据登录 BMC 并转发，
    用户无需再输入 BMC 账号密码；只读账号 403，不能登录。
    """
    if not can_write("server"):
        abort(403)
    d = q("SELECT id, host, name, domain FROM device WHERE id=%s", (did,), one=True)
    if not d or d["domain"] != "server":
        abort(404)
    ip = (d.get("host") or "").strip()
    host = mon_bmcproxy.find_host(ip=ip)
    if not host or not host.get("user") or not host.get("pwd"):
        return ("<div class='hintbox'>❌ 该服务器没有 BMC 登录凭据（bmc.json 未登记），"
                "无法免密登录。请在 h3c-monitor/conf/bmc.json 补登。</div>", 502)
    body = request.get_data() or None
    fwd_headers = {k: v for k, v in request.headers
                   if k.lower() in ("content-type", "accept", "x-requested-with")}
    st, ctype, data, extra = mon_bmcproxy.proxy(
        did, ip, host.get("user"), host.get("pwd"),
        sub or "index.html", method=request.method, body=body, headers=fwd_headers)
    resp = Response(data, status=st)
    resp.headers["Content-Type"] = ctype or "application/octet-stream"
    for k, v in extra:
        resp.headers.add(k, v)
    return resp


@app.route("/device/<int:did>")
@login_required
def device_view(did):
    d = q("""SELECT d.*, s.status, s.status_text, s.metrics_json, s.last_seen
             FROM device d LEFT JOIN device_status s ON s.device_id=d.id WHERE d.id=%s""", (did,), one=True)
    if not d:
        abort(404)
    if not can_read(d["domain"]):
        flash("该设备属于「%s」，当前账号没有查看权限"
              % DOMAIN_CN.get(d["domain"], d["domain"]))
        return redirect(url_for("home"))
    days = retention_days()
    # ---- 时间范围：预设（1h/6h/24h/7d/全部）或自定义起止时间 ----
    # metric_history 只保留 retention_days 天，超出范围查不到数据。
    rng, t_from, t_to = _parse_chart_range(days)
    # 图表顺序：按业务重要性固定排序（原来的 DISTINCT 无序 + 截前 4 个，
    # 新增指标后会把老图表挤掉）。单位标注让 Y 轴含义明确。
    METRIC_ORDER = [("cpu", "%"), ("mem", "%"), ("temp", "℃"),
                    ("ports_up", ""), ("resp_ms", "ms"), ("alive", ""),
                    ("power_watts", "W"), ("disk_ok", "")]
    # 图表标题用中文，原始 metric 名只给开发者看
    METRIC_CN = {"cpu": "CPU 使用率", "mem": "内存使用率", "temp": "温度",
                 "ports_up": "端口 UP 数", "resp_ms": "响应时间",
                 "alive": "存活状态", "power_watts": "功耗", "disk_ok": "正常磁盘数"}
    have = {m["metric"] for m in q(
        "SELECT DISTINCT metric FROM metric_history WHERE device_id=%s", (did,))}
    ordered = [(k, u) for k, u in METRIC_ORDER if k in have]
    colors = ["#2f7cf6", "#e5484d", "#f5a524", "#17a673"]
    charts = []
    for i, (mrow, unit) in enumerate(ordered[:8]):
        if t_from and t_to:
            hist = q("""SELECT ts, value FROM metric_history
                         WHERE device_id=%s AND metric=%s AND ts BETWEEN %s AND %s
                         ORDER BY ts""", (did, mrow, t_from, t_to))
        else:
            hist = q(f"""SELECT ts, value FROM metric_history WHERE device_id=%s AND metric=%s
                         AND ts >= NOW() - INTERVAL {days} DAY ORDER BY ts""", (did, mrow))
        if not hist:
            continue
        # 降采样：点数太多时按桶取极值，保留尖峰又不拖慢浏览器
        pts = _downsample([(h["ts"].timestamp(), h["value"]) for h in hist])
        # 存活状态是 0/1 二值，固定 Y 轴 0~1：贴顶=在线，掉底=离线
        yr = (0, 1) if mrow == "alive" else None
        charts.append(line_chart([(METRIC_CN.get(mrow, mrow), [p[1] for p in pts],
                                   colors[i % 4])],
                                 ts=[p[0] for p in pts],
                                 unit=unit, y_range=yr,
                                 title=f"{METRIC_CN.get(mrow, mrow)}（{rng}）"))
    alerts = q("""SELECT * FROM alert_event WHERE device_id=%s ORDER BY started_at DESC LIMIT 20""", (did,))
    arows = "".join(
        f"<tr><td>{a['started_at']:%m-%d %H:%M}</td><td>{_e(a['level'])}</td><td>{_e(a['title'])}</td>"
        f"<td>{'未恢复' if a['status']=='firing' else ('已确认' if a['status']=='acked' else '已恢复')}</td></tr>"
        for a in alerts) or "<tr><td colspan=4 class='muted'>无告警记录</td></tr>"
    shots = q("""SELECT * FROM screenshot WHERE device_id=%s ORDER BY captured_at DESC LIMIT 8""", (did,))
    scards = "".join(
        f"<div class='shot'><a href='/shots/{s['rel_path']}' target='_blank'>"
        f"<img src='/shots/{s['rel_path']}' loading='lazy'></a>"
        f"<div class='cap'>{s['captured_at']:%m-%d %H:%M}</div></div>" for s in shots)

    st = d["status"] or "unknown"
    src_cn = "采集器维护" if (d.get("source") or "auto") == "auto" else "手工维护"
    vbtn = ""
    if d["domain"] == "exhibition" and can_write("exhibition") and (d.get("host") or "").strip():
        vbtn = (f"<a class='btn-sm' href='/vnc/{did}' target='_blank' "
                f"title=\"在新标签页打开该屏的网页 VNC 控制台\">🖥️ VNC 直连</a>")
    sw3d = ""
    if d["domain"] == "switch":
        sw3d = (f"<a class='btn-sm' href='/switch/{did}' "
                f"title='3D 端口面板与命令行配置'>🔀 3D 端口 / 命令行</a>")
    # 交换机：顶部加 7 天存活率概览（基于平台自身历史采样）
    alive_box = ""
    if d["domain"] == "switch":
        ar = _alive_rate(did, days)
        if ar:
            rate, cls = ar["rate"], ("ok" if ar["rate"] >= 99.9
                                     else ("warn" if ar["rate"] >= 99 else "bad"))
            alive_box = (f"<div class='card'><div class='hd'>📶 近 {days} 天存活率</div>"
                         f"<div class='big'><span class='pill {cls}'>{rate:.2f}%</span></div>"
                         f"<div class='sub'>采样 {ar['samples']} 次 · 离线 {ar['down']} 次 · "
                         f"覆盖 {ar['first_ts']:%m-%d %H:%M} ~ {ar['last_ts']:%m-%d %H:%M}</div></div>")
    # 指标口径说明（存活/响应时间为新增指标，需要讲清楚怎么来的）
    if d["domain"] == "switch":
        alive_box += ("<div class='hintbox'>📶 <b>存活率</b>＝采集器每轮 SNMP 探活"
                      f"（{retention_days()} 天窗口）在线次数 ÷ 采样次数；"
                      "<b>响应时间</b>＝设备 SNMP 探测往返耗时（毫秒），"
                      "数值越高说明设备越繁忙或链路越拥塞；"
                      "<b>存活状态</b>图中贴顶＝在线、掉底＝离线。</div>")
    body = f"""<h2>{_e(d['name'])} <span class="pill {STATUS_CLS.get(st,'unk')}">{STATUS_CN.get(st,st)}</span> {vbtn} {sw3d}</h2>
    <div class="card"><div class="sub">类别 {DOMAIN_CN.get(d['domain'])} · 地址 {_e(d['host'])} ·
      角色 {_e(d['role'])} · 位置 {_e(d['location'])} · 最近采集 {d['last_seen'] or '-'}</div>
      <div class="sub">标识码 {_e(d['code'])} · 维护方式 {src_cn}</div>
      <div class="sub">说明：{_e(d['status_text']) or '-'}</div></div>
    {alive_box}
    {_chart_range_bar(rng, days, did)}
    <div class="grid2">{''.join(charts) or '<div class="empty">该时间范围内暂无历史数据</div>'}</div>
    <h2>告警记录</h2><table><thead><tr><th>时间</th><th>级别</th><th>告警</th><th>状态</th></tr></thead>
    <tbody>{arows}</tbody></table>
    <h2>相关截图</h2><div class="shots">{scards or "<div class='empty'>暂无截图</div>"}</div>
    <script>{CHART_HOVER_JS}</script>"""
    return page(d["name"], body, d["domain"])


@app.route("/shots")
@login_required
def shots_view():
    """截图库。

    **按「组」组织**：一组 = 同一时刻抓的所有屏幕（rel_path 形如
    `2026-11-16/ls9_163804/report.png`，组键 = `2026-11-16_163804`）。
    原来按行 LIMIT 300 一次性渲染几百张 600KB~1.4MB 的大图 → 页面极慢。
    现在：默认只显示最近一组，翻页每次再加载 2 组；每组单独折叠、按需加载图片。
    """
    if not can_read("exhibition"):
        flash("截图库属于「展厅大屏」，当前账号没有查看权限")
        return redirect(url_for("home"))
    days = retention_days()
    day = (request.args.get("d") or "").strip()
    page_no = max(1, int(request.args.get("p") or 1))

    # 组列表：按组键聚合，只取分组统计（GROUP BY 走索引，不拉图片行）
    # 组键 = rel_path 的「<日期>/<目标>_<时间戳>」中的 日期 + 时间戳，
    # 直接从字符串切，**不用 DATE_FORMAT**（%Y 会被 pymysql 当占位符 → ValueError）。
    where = "captured_at >= NOW() - INTERVAL %s DAY"
    args = [days]
    if day:
        where += " AND DATE(captured_at)=%s"
        args.append(day)
    grp_expr = (f"CONCAT(SUBSTRING_INDEX(rel_path,CHAR(47),1),'_',"
                 f"SUBSTRING_INDEX(SUBSTRING_INDEX(SUBSTRING_INDEX(rel_path,"
                 f"CHAR(47),2),CHAR(47),-1),CHAR(95),-1))")
    groups = q(f"""SELECT {grp_expr} g, COUNT(*) n, MIN(captured_at) first_at,
                         SUM(kind='anomaly') anom
                  FROM screenshot WHERE {where}
                  GROUP BY g ORDER BY g DESC""", args)
    glist = []
    for r in groups:
        gk = str(r["g"] or "")          # 2026-11-16_163804
        if not gk or gk == "NULL":
            continue
        at = str(r["first_at"] or "")[:19]
        glist.append({"key": gk, "label": at.replace("_", " "), "n": int(r["n"] or 0),
                      "anom": int(r["anom"] or 0), "at": at})

    # 分页：固定每页 2 组（组边界稳定，翻页不会重复/漏组）。
    # 但**首页只渲染最近 1 组**（需求：网页预存图片，只显示最近一组截图），
    # 第 2 组以「下一组」入口形式给出 → 翻到第 2 页才真正加载。
    per_page = 2
    total = len(glist)
    pages = max(1, (total + per_page - 1) // per_page)
    if page_no > pages:
        page_no = pages
    cur = glist[(page_no - 1) * per_page: page_no * per_page]
    if page_no == 1 and len(cur) > 1:
        cur = cur[:1]          # 首页只出最近一组

    # 当前页这些组的图片行
    cards = ""
    for g in cur:
        gk = g["key"]
        # 组键 = <日期>_<时间戳>；rel_path 的目录名是 <目标>_<时间戳>，
        # 日期在第一段 → 两者都比对，避免不同日期的同一时刻被混为一组
        rows = q(f"""SELECT rel_path, kind, captured_at, size_bytes, domain, device_id
                     FROM screenshot
                     WHERE SUBSTRING_INDEX(rel_path,CHAR(47),1) = %s
                       AND SUBSTRING_INDEX(SUBSTRING_INDEX(SUBSTRING_INDEX(
                             rel_path,CHAR(47),2),CHAR(47),-1),CHAR(95),-1) = %s
                       AND captured_at >= NOW() - INTERVAL %s DAY
                     ORDER BY kind, rel_path""",
                 (gk.partition("_")[0], gk.partition("_")[2], days))
        if not rows:
            continue
        # 按目标分组：每个目标一张总览图 + 可能的异常图
        by_dev = {}
        for s in rows:
            dev = s["rel_path"].split("/")[-2] if "/" in s["rel_path"] else s["rel_path"]
            by_dev.setdefault(dev, []).append(s)
        tiles = ""
        for dev in sorted(by_dev):
            imgs = by_dev[dev]
            ov = next((x for x in imgs if x["kind"] == "overview"), None)
            main = ov or imgs[0]
            extra = "".join(
                f"<a class='xshot' href='/shots/{x['rel_path']}' target='_blank' title='{_e(x['rel_path'])}'>"
                f"<img src='/shots/{x['rel_path']}' loading='lazy'></a>"
                for x in imgs if x["rel_path"] != main["rel_path"])
            anom_cls = " shot-anom" if any(x["kind"] == "anomaly" for x in imgs) else ""
            tiles += (f"<div class='shot{anom_cls}'>"
                      f"<a href='/shots/{main['rel_path']}' target='_blank'>"
                      f"<img src='/shots/{main['rel_path']}' loading='lazy'></a>"
                      f"<div class='cap'><b>{_e(dev)}</b>"
                      f"{' · <span class=tag>异常</span>' if anom_cls else ''}"
                      f" · {main['size_bytes']//1024}KB</div>"
                      f"{('<div class=xrow>' + extra + '</div>') if extra else ''}"
                      f"</div>")
        cards += (f"<section class='shotgrp' data-gkey='{_e(gk)}'>"
                  f"<h3>📷 {g['label']} <span class='muted'>"
                  f"{g['n']} 张 · {g['anom']} 异常</span></h3>"
                  f"<div class='shots'>{tiles}</div></section>")

    # 分页条
    def _pg(pn, label, dis=False):
        if dis:
            return "<span class='pill unk'>%s</span>" % label
        cls = "ok" if pn == page_no else "unk"
        return (f"<a href='{_shots_url(day, pn)}'>"
                f"<span class='pill {cls}'>{label}</span></a>")

    pnav = " ".join([
        _pg(page_no - 1, "上一页", dis=(page_no <= 1)),
        f"<span class='pill ok'>第 {page_no} / {pages} 页</span>",
        _pg(page_no + 1, "下一页", dis=(page_no >= pages)),
    ])

    # 日期导航（组数）
    days_rows = q(f"""SELECT DATE(captured_at) d, COUNT(*) c FROM screenshot
                      WHERE captured_at >= NOW() - INTERVAL {days} DAY
                      GROUP BY DATE(captured_at) ORDER BY d DESC""")
    nav = " ".join(
        f"<a href='{_shots_url(r['d'], 1)}'><span class='pill {'ok' if str(r['d'])==day else 'unk'}'>"
        f"{r['d']}（{r['c']}）</span></a>" for r in days_rows)

    body = (f"<h2>截图库（保留 {days} 天 · 共 {total} 组）</h2>"
            f"<div class='shotbar'>{_snapshot_btn()}"
            f"<span class='muted'>立即截取会重新抓一遍所有屏幕，约需 5 分钟</span></div>"
            f"<div class='shotbar'>{nav} <a href='/shots'>全部日期</a></div>"
            f"<div class='shotbar'>{pnav}</div>"
            f"{cards or '<div class=empty>暂无截图</div>'}"
            f"<div class='shotbar'>{pnav}</div>"
            f"<div id='shotmsg'></div>"
            f"<script>{SNAPSHOT_JS}</script>")
    return page("截图库", body, "shots")


def _shots_url(day: str, p: int) -> str:
    """截图库分页链接。"""
    u = "/shots"
    if day:
        u += "?d=%s" % day
        if p > 1:
            u += "&p=%d" % p
    elif p > 1:
        u += "?p=%d" % p
    return u


# ---------------- 「立即截取」：平台 → 采集机跑一轮巡检 ----------------
SNAPSHOT_JS = r"""
(function () {
  var btn = document.getElementById('snapBtn');
  var msg = document.getElementById('shotmsg');
  if (!btn) return;
  function say(html, cls) {
    if (!msg) return;
    msg.innerHTML = "<div class='flash " + (cls || '') + "'>" + html + "</div>";
  }
  btn.addEventListener('click', function () {
    if (!confirm('立即抓取所有屏幕的实时画面吗？\n\n'
      + '会重新跑一轮巡检（24 个目标），约需 5 分钟。\n'
      + '抓完自动上传到截图库。期间请勿重复点击。')) return;
    btn.disabled = true;
    btn.textContent = '正在启动…';
    say('正在启动截取任务…');
    fetch('/api/shots/snapshot', {method: 'POST', headers: {'X-Requested-With': 'fetch'}})
      .then(function (r) { return r.json().then(function (j) { return [r.status, j]; }); })
      .then(function (pair) {
        var st = pair[0], j = pair[1];
        if (st !== 200 || !j.ok) {
          throw new Error((j && j.error) || ('HTTP ' + st));
        }
        say('已开始抓取实时画面，约需 5 分钟。抓完会自动刷新页面。', '');
        poll();
      })
      .catch(function (e) {
        btn.disabled = false;
        btn.textContent = '📸 立即截取';
        say('启动失败：' + e.message, 'err');
      });
  });
  function poll() {
    fetch('/api/shots/snapshot/status', {headers: {'X-Requested-With': 'fetch'}})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var s = (j && j.state) || {};
        if (s.status === 'running') {
          say('正在抓取实时画面…（开始于 ' + (s.started_at || '') + '），约需 5 分钟', '');
          setTimeout(poll, 8000);
        } else if (s.status === 'success') {
          say('✅ 抓取完成（' + (s.finished_at || '') + '），正在刷新截图库…', '');
          setTimeout(function () { location.reload(); }, 1500);
        } else if (s.status === 'failed') {
          btn.disabled = false;
          btn.textContent = '📸 立即截取';
          say('❌ 抓取失败：' + (s.message || '未知错误'), 'err');
        } else {
          setTimeout(poll, 5000);
        }
      })
      .catch(function () { setTimeout(poll, 8000); });
  }
})();
"""


def _snapshot_btn() -> str:
    """截图库页的「立即截取」按钮。"""
    if not can_write("exhibition"):
        return "<span class='muted'>立即截取（无修改权限）</span>"
    return ("<button id='snapBtn' class='btn-sm'>📸 立即截取</button>")


@app.route("/api/shots/snapshot", methods=["POST"])
@login_required
def api_shots_snapshot():
    """触发采集机立刻跑一轮巡检（抓实时画面）。"""
    if not can_write("exhibition"):
        abort(403)
    import urllib.parse
    import urllib.request
    api = FILE_CFG.get("exhibition_api") or {}
    base = str(api.get("collector_url") or api.get("base_url") or "").rstrip("/")
    token = str(api.get("token") or "")
    if not base:
        return jsonify({"ok": False, "error": "未配置 exhibition_api.collector_url"}), 500
    url = base + "/bot/snapshot?" + urllib.parse.urlencode({"token": token})
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8"))
    except Exception as exc:                                  # noqa: BLE001
        return jsonify({"ok": False, "error": "调用采集机失败：%s" % exc}), 502
    if not j.get("ok"):
        return jsonify({"ok": False, "error": j.get("error") or "采集机拒绝执行"}), 502
    _audit("shots_snapshot", "collector", str(j.get("detail") or "")[:200], True, "网页")
    return jsonify({"ok": True, "detail": j.get("detail") or ""})


@app.route("/api/shots/snapshot/status")
@login_required
def api_shots_snapshot_status():
    """查询「立即截取」进度。"""
    if not can_read("exhibition"):
        abort(403)
    import urllib.parse
    import urllib.request
    api = FILE_CFG.get("exhibition_api") or {}
    base = str(api.get("collector_url") or api.get("base_url") or "").rstrip("/")
    token = str(api.get("token") or "")
    if not base:
        return jsonify({"ok": False, "state": {"status": "idle"}}), 200
    url = base + "/bot/snapshot/status?" + urllib.parse.urlencode({"token": token})
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        return jsonify({"ok": True, "state": j.get("state") or {}})
    except Exception as exc:                                  # noqa: BLE001
        return jsonify({"ok": False, "state": {"status": "unknown"},
                        "error": str(exc)[:200]}), 200


@app.route("/shots/<path:rel>")
@login_required
def shot_file(rel):
    if not can_read("exhibition"):
        abort(403)
    rel = rel.replace("\\", "/")
    if ".." in rel or rel.startswith("/"):
        abort(404)
    resp = send_from_directory(SHOTS_ROOT, rel)
    # 截图文件名带时间戳，内容不会变 → 长缓存，浏览器翻页回来直接用本地副本，
    # 不再重复下载几百 MB 的大图（原页面慢的主因之一）。
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


EXH_CFG = "/opt/exh-monitor/config.json"
# /config 上的键 -> 巡检程序 config.json 的 (段, 键, 类型)
EXH_CFG_MAP = {
    "exh_interval_minutes": ("schedule", "interval_minutes", int),
    "exh_connect_timeout_seconds": ("exh", "connect_timeout_seconds", int),
}


def _sync_exh_config(form) -> str:
    """把 /config 里改的「展厅大屏巡检」配置写回巡检程序的 config.json。

    平台与展厅巡检跑在同一台机器（平台主机），直接改文件即可；巡检 --loop 每轮
    结束会重新加载配置，所以**下一轮自动生效，不用重启服务**。
    返回一句提示（追加到 flash 文案里）。
    """
    try:
        import os as _os
        import shutil as _sh
        if not _os.path.exists(EXH_CFG):
            return ""
        todo = {k: v for k, v in EXH_CFG_MAP.items() if k in (form or {})}
        if not todo:
            return ""
        cfg = json.loads(open(EXH_CFG, encoding="utf-8").read())
    except Exception as exc:                                    # noqa: BLE001
        print("[config] 读取展厅巡检配置失败：%s" % exc)
        return ""
    changed = []
    for k, (sec, key, cast) in todo.items():
        try:
            val = cast(str(form[k]).strip())
        except (TypeError, ValueError):
            continue
        cfg.setdefault(sec, {})[key] = val
        changed.append("%s=%s" % (key, val))
    if not changed:
        return ""
    try:
        _sh.copy2(EXH_CFG, "%s.bak-%s" % (EXH_CFG, time.strftime("%Y%m%d-%H%M%S")))
        open(EXH_CFG, "w", encoding="utf-8").write(
            json.dumps(cfg, ensure_ascii=False, indent=1))
        print("[config] 已同步展厅巡检配置：%s" % ", ".join(changed))
        return "（展厅巡检配置已同步：%s，下一轮生效，无需重启）" % ", ".join(changed)
    except Exception as exc:                                    # noqa: BLE001
        print("[config] 同步展厅巡检配置失败：%s" % exc)
        return ""

def _push_exh_interval(value: int) -> str:
    """把「展厅大屏巡检间隔」下发到采集机 162.170 的报表服务。

    平台 exhibition_api.base_url 指向 平台主机:8081（实测无监听，历史遗留），
    所以用新增的 collector_url 直连采集机；token 复用同一段的 bot_token。
    采集机巡检每轮重新加载 config.json，下发后下一轮自动生效，无需重启服务。
    """
    import urllib.parse
    import urllib.request
    try:
        api = FILE_CFG.get("exhibition_api") or {}
        base = str(api.get("collector_url") or api.get("base_url") or "").rstrip("/")
        token = str(api.get("token") or "")
        if not base:
            return "（未配置 exhibition_api.collector_url，未下发到采集机）"
        url = base + "/bot/config?" + urllib.parse.urlencode(
            {"token": token, "interval": int(value)})
        with urllib.request.urlopen(url, timeout=10) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("ok"):
            return "（已下发采集机：%s）" % (j.get("detail") or "OK")
        return "（下发采集机失败：%s）" % (j.get("error") or "未知错误")
    except Exception as exc:                                  # noqa: BLE001
        return "（下发采集机异常：%s）" % exc

def _save_watch_cfg(f, old) -> str:
    """保存展厅大屏的「监控内容」勾选设置。

    动作：
      1. 读表单勾选 → 拆成「告警白名单」与「专项检测开关」
      2. 下发采集机（写它的 config.json，下一轮巡检生效）
      3. 同步写回平台 device.watch_json（让列表页立刻显示新值，
         不用等下一轮上报）

    返回给用户看的提示文字。
    """
    slug = (old.get("code") or "").strip()
    if not slug:
        return ""
    # 只有表单里真的出现 watch_ 字段才认为用户改过（否则是别的域提交）
    keys = [k for k in f.keys() if k.startswith("watch_")]
    if not keys:
        return ""

    on = {k[len("watch_"):] for k in keys if f.get(k) in ("1", "on", "true")}
    basic = [it["k"] for it in WATCH_CHECK_ITEMS if it.get("basic")]
    switch = [it for it in WATCH_CHECK_ITEMS if it.get("switch")]

    # 基础检测项 → 告警白名单（未勾 = 不告警；全勾 = 不限制）
    ak = [k for k in basic if k in on]
    ak_restricted = len(ak) < len(basic)
    alert_kinds = ak if ak_restricted else []

    spec = {
        "alert_kinds": ak if ak_restricted else [],
        "change_alert": "big_change" in on,
        "fullscreen_check": "fullscreen" in on,
    }
    if "scroll" in on:
        times = [x.strip() for x in (f.get("watch_scroll_times") or "").split(",")
                 if x.strip()]
        spec["scroll_times"] = times or ["09:30", "13:00"]
    else:
        spec["scroll_times"] = []

    # 下发采集机
    note = _push_exh_watch({slug: spec})

    # 同步写回平台（立刻反映新值）
    try:
        w = _watch_of(old)
        checks = [k for k in basic if (not ak_restricted) or (k in ak)]
        for it in switch:
            k = it["k"]
            if it.get("switch") == "scroll":
                if spec["scroll_times"]:
                    checks.append(k)
            elif k == "big_change":
                if spec["change_alert"]:
                    checks.append(k)
            elif k == "fullscreen":
                if spec["fullscreen_check"]:
                    checks.append(k)
        w["checks"] = checks
        w["alert_kinds"] = ak if ak_restricted else []
        w["scroll_times"] = spec["scroll_times"]
        ex("UPDATE device SET watch_json=%s WHERE id=%s",
           (json.dumps(w, ensure_ascii=False), old["id"]))
    except Exception as exc:                                  # noqa: BLE001
        note += "（平台侧显示同步失败：%s）" % exc
    return note


def _push_exh_watch(items: dict) -> str:
    """把「每块屏监控什么」下发到采集机 162.170。

    复用 /bot/config 通道（token 同一段），采集机把设置写进本机 config.json，
    巡检每轮重新加载配置 → 下一轮自动生效，无需重启任何服务。

    items: {slug: {"checks": [...], "alert_kinds": [...],
                   "change_alert": bool, "fullscreen_check": bool,
                   "scroll_times": [...]}}
    """
    import urllib.parse
    import urllib.request
    try:
        api = FILE_CFG.get("exhibition_api") or {}
        base = str(api.get("collector_url") or api.get("base_url") or "").rstrip("/")
        token = str(api.get("token") or "")
        if not base:
            return "（未配置 exhibition_api.collector_url，未下发到采集机）"
        payload = json.dumps({"targets": items}, ensure_ascii=False)
        url = base + "/bot/config?" + urllib.parse.urlencode(
            {"token": token, "watch": payload})
        with urllib.request.urlopen(url, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("ok"):
            return "（已下发采集机：%s）" % (j.get("detail") or "OK")
        return "（下发采集机失败：%s）" % (j.get("error") or "未知错误")
    except Exception as exc:                                  # noqa: BLE001
        return "（下发采集机异常：%s）" % exc


@app.route("/config", methods=["GET", "POST"])
@admin_required
def config_view():
    if request.method == "POST":
        if not is_admin():
            abort(403)
        keys = [k for k in request.form.keys() if re.match(r"^[a-z_0-9]+$", k)]
        for k in keys:
            ex("UPDATE app_config SET v=%s WHERE k=%s", (str(request.form[k]).strip(), k))
        # 「展厅大屏巡检间隔」是唯一入口：自动联动平台采集间隔，并下发到采集机
        note = ""
        raw = (request.form.get("exh_interval_minutes") or "").strip()
        if raw:
            try:
                iv = int(raw)
            except ValueError:
                iv = 0
            if 1 <= iv <= 120:
                ex("UPDATE app_config SET v=%s WHERE k='interval_exhibition'", (str(iv),))
                ex("UPDATE app_config SET v=%s WHERE k='exh_interval_minutes'", (str(iv),))
                note = _push_exh_interval(iv)
            else:
                note = "（⚠️ 展厅巡检间隔需为 1~120 的整数，未联动下发）"
        conf(reload=True)
        flash("配置已保存并生效" + _sync_exh_config(request.form) + note)
        return redirect(url_for("config_view"))
    rows = q("SELECT * FROM app_config WHERE grp <> 'legacy' OR grp IS NULL ORDER BY grp, k")
    grp_cn = {
        "general": "通用",
        "domain": "监控启停",
        "interval": "采集间隔（按设备类型）",
        "exh": "展厅大屏巡检",
        "th_switch": "告警阈值 · 交换机",
        "th_server": "告警阈值 · 服务器",
        "th_exhibition": "告警阈值 · 展厅大屏",
        "notify": "钉钉机器人",
    }
    dis = "" if is_admin() else "disabled"
    blocks = []
    for g, cn in grp_cn.items():
        items = [r for r in rows if r["grp"] == g]
        if not items:
            continue
        fields = []
        for r in items:
            if r["k"] == "interval_exhibition":
                continue  # 已合并进「展厅大屏巡检间隔」，保存时自动同步
            itype = "text"
            if r["k"].endswith("_enabled"):
                itype = "select"
            elif re.match(r"^-?[0-9]+(\.[0-9]+)?$", r["v"] or ""):
                itype = "number"
            if itype == "select":
                opts = "".join(f"<option value='{v}' {'selected' if r['v']==v else ''}>{t}</option>"
                               for v, t in (("1", "启用"), ("0", "停用")))
                inp = f"<select name='{r['k']}' {dis}>{opts}</select>"
            else:
                inp = f"<input name='{r['k']}' value='{_e(r['v'])}' type='{itype}' {dis}>"
            fields.append(f"<div><label>{_e(r['label']) or r['k']}<span class='tag'>{r['k']}</span></label>{inp}</div>")
        blocks.append(f"<h2>{cn}</h2><div class='frm'>{''.join(fields)}</div>")
    btn = ("<button type='submit'>保存配置</button>" if is_admin()
           else "<div class='muted' style='margin-top:14px'>只读账号无法修改配置。</div>")
    body = (f"<h2>平台配置（保存后立即生效）</h2><form class='cfg' method='post'>{''.join(blocks)}"
            f"{btn}</form>"
            f"<div class='hintbox'>说明：<b>采集间隔</b>按设备类型分别设置（交换机/服务器/展厅）；"
            f"<b>告警阈值</b>也按类型分开（每类各自的 CPU、内存、温度预警与严重值）。"
            f"采集器每分钟检查一次，到达各类型设定的间隔才真正采集。"
            f"<b>展厅大屏巡检间隔</b>只保留一项：保存时同时作用于平台展厅采集，"
            f"并自动下发到采集机 162.170；采集机每分钟检查一次，间隔到点即巡检，无需重启。"
            f"设备的增删改请到 <a href='/devices'>设备管理</a>。</div>")
    return page("配置", body, "config")


# --------------------------------------------------------------------------
# MAC 地址登记（交换机二级菜单）：xlsx 台账 + 登记/修改/删除 + 可选钉钉推送
# 实时推送是可选项（表单里勾选）；每天 9:00 由采集器统一推送日报（统计 + 当天操作明细，
# 见 tools/collect.py::mac_daily_report）。所有操作落 mac_op_log 供日报汇总。
# --------------------------------------------------------------------------
MAC_REGIONS = ("无线", "A区有线", "B区有线", "C区有线")
MAC_FIELDS = ("name", "dept", "post", "dev_type", "region", "vlan", "note")
MAC_FIELD_CN = {"name": "使用人", "dept": "部门", "post": "岗位",
                "dev_type": "设备", "region": "区域", "vlan": "VLAN", "note": "备注"}

# MAC 导出列：([(列头, 取值函数)])
# JSON 导出用英文 key（便于程序处理），Excel 用中文列头。
MAC_EXPORT_COLS = (
    ("mac_fmt",   "MAC地址"),
    ("name",      "使用人"),
    ("dept",      "部门"),
    ("post",      "岗位"),
    ("dev_type",  "设备类型"),
    ("region",    "区域"),
    ("vlan",      "VLAN"),
    ("note",      "备注"),
    ("source",    "来源"),
    ("conflict",  "转手冲突"),
    ("updated_at", "更新时间"),
)


def _xml_escape(s) -> str:
    """最小 XML 转义（xlsx 单元格文本）。"""
    return (str(s if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _xlsx_col_letter(n: int) -> str:
    """1 -> A, 27 -> AA。"""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _build_xlsx(headers: list, rows: list) -> bytes:
    """用标准库 zipfile+XML 生成最小合法的 .xlsx（服务器无 openpyxl 时的零依赖方案）。

    headers: 中文列头列表；rows: 二维数据（每行与 headers 等长）。
    单元格统一用 inlineStr，避免共享字符串表；数字/文本都能正确显示。
    """
    import io
    import zipfile

    def _row_xml(values, rowno):
        cells = []
        for i, v in enumerate(values, 1):
            ref = "%s%d" % (_xlsx_col_letter(i), rowno)
            txt = _xml_escape(v)
            # 前导零 / 纯数字也按文本存，避免 MAC、VLAN 被 Excel 改写
            cells.append('<c r="%s" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                         % (ref, txt))
        return '<row r="%d">%s</row>' % (rowno, "".join(cells))

    sheet_rows = [_row_xml(headers, 1)]
    for ri, r in enumerate(rows, 2):
        sheet_rows.append(_row_xml(r, ri))
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>%s</sheetData></worksheet>'
    ) % "".join(sheet_rows)

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>')
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>')
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="MAC登记" sheetId="1" r:id="rId1"/></sheets></workbook>')
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def mac_ding_send(title, md):
    """MAC 登记机器人推送。webhook 与加签密钥存 /config（grp=notify）。"""
    cf = conf()
    url = (cf.get("mac_ding_webhook") or "").strip()
    secret = (cf.get("mac_ding_secret") or "").strip()
    if not url:
        return False, "未配置 mac_ding_webhook（/config → 钉钉机器人）"
    try:
        if secret:
            ts = str(round(time.time() * 1000))
            sign = base64.b64encode(hmac.new(
                secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                hashlib.sha256).digest()).decode()
            url += "&timestamp=%s&sign=%s" % (ts, urllib.parse.quote_plus(sign))
        req = urllib.request.Request(
            url, data=json.dumps({"msgtype": "markdown",
                                  "markdown": {"title": title, "text": md}}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            out = json.loads(resp.read().decode("utf-8", "replace"))
        if out.get("errcode") != 0:
            return False, "钉钉 errcode=%s %s" % (out.get("errcode"), out.get("errmsg"))
        return True, ""
    except Exception as e:
        return False, str(e)[:200]


def mac_stats():
    """统计：总数 / 今日新增·修改·删除（操作日志）/ 转手冲突 / 区域分布。"""
    total = q("SELECT COUNT(*) c FROM mac_registry", one=True)["c"]
    try:
        n_add = q("SELECT COUNT(*) c FROM mac_op_log WHERE op='add' AND created_at>=CURDATE()",
                  one=True)["c"] or 0
        n_edit = q("SELECT COUNT(*) c FROM mac_op_log WHERE op='edit' AND created_at>=CURDATE()",
                   one=True)["c"] or 0
        n_del = q("SELECT COUNT(*) c FROM mac_op_log WHERE op='del' AND created_at>=CURDATE()",
                  one=True)["c"] or 0
    except Exception:
        n_add = n_edit = n_del = 0
    cf_n = q("SELECT COUNT(*) c FROM mac_registry WHERE conflict=1", one=True)["c"]
    by_region = q("SELECT region, COUNT(*) c FROM mac_registry "
                  "GROUP BY region ORDER BY c DESC")
    return total, n_add, n_edit, n_del, cf_n, by_region


def _mac_log(op, key, macf, name, summary, pushed, by):
    """操作落日志（每天 9 点日报的数据源）。"""
    try:
        ex("INSERT INTO mac_op_log (op, mac, mac_fmt, name, summary, pushed, by_user) "
           "VALUES (%s,%s,%s,%s,%s,%s,%s)",
           (op, key, macf, name or "", (summary or "")[:480], 1 if pushed else 0, (by or "")[:58]))
    except Exception:
        pass


def _mac_push_op(op, macf, info, by, changed=None):
    """单条操作实时推送（可选）。op ∈ add/edit/del。"""
    total, n_add, n_edit, n_del, cf_n, by_region = mac_stats()
    op_cn = {"add": "新增", "edit": "修改", "del": "删除"}.get(op, op)
    md = ["### 📒 MAC 地址登记 · %s" % op_cn, ""]
    md.append("- **MAC**：%s" % macf)
    if op == "del":
        md.append("- **使用人**：%s" % (info.get("name") or "-"))
        md.append("- **部门**：%s" % (info.get("dept") or "-"))
        md.append("- **设备**：%s ｜ 区域：%s" % (info.get("dev_type") or "-",
                                             info.get("region") or "-"))
    else:
        md.append("- **使用人**：%s" % (info.get("name") or "-"))
        md.append("- **部门**：%s" % (info.get("dept") or "-"))
        if info.get("post"):
            md.append("- **岗位**：%s" % info["post"])
        if info.get("dev_type"):
            md.append("- **设备**：%s" % info["dev_type"])
        if info.get("region"):
            md.append("- **区域**：%s" % info["region"])
        if info.get("vlan"):
            md.append("- **VLAN**：%s" % info["vlan"])
        if info.get("note"):
            md.append("- **备注**：%s" % info["note"])
    if op == "edit" and changed:
        md.append("")
        md.append("**变更内容**：")
        for cn, old, new in changed:
            md.append("- %s：%s → %s" % (cn, old, new))
    md.append("- **操作人**：%s（平台账号）" % by)
    md.append("")
    md.append("**当前统计**：登记共 **%s** 条 ｜ 今日 新增 %s · 修改 %s · 删除 %s ｜ 转手冲突 %s"
              % (total, n_add, n_edit, n_del, cf_n))
    if by_region:
        md.append("")
        md.append("区域分布：" + " ｜ ".join("%s **%s**" % (r["region"] or "未分区", r["c"])
                                       for r in by_region))
    return mac_ding_send("MAC 地址登记" + op_cn, "\n".join(md))


MAC_PAGE_JS = r"""
function macFill(d) {
  var fm = document.getElementById('macform');
  fm.mac.value = d.dash; fm.name.value = d.name; fm.dept.value = d.dept;
  fm.post.value = d.post; fm.dev_type.value = d.dev;
  fm.region.value = d.region; fm.vlan.value = d.vlan; fm.note.value = d.note;
}
function macEdit(btn) {
  var d = JSON.parse(btn.getAttribute('data-dj'));
  var fm = document.getElementById('macform');
  fm.op.value = 'edit'; fm.orig.value = d.mac;
  macFill(d); macVlanReq();  // MAC 输入框保持可编辑：换网卡 / 录错时可直接改 MAC
  document.getElementById('mac_submit').textContent = '💾 保存修改';
  document.getElementById('mac_cancel').style.display = '';
  document.getElementById('macform_card').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function macDel(btn) {
  var d = JSON.parse(btn.getAttribute('data-dj'));
  var fm = document.getElementById('macform');
  var extra = fm.push.checked ? '\n并同步推送钉钉' : '';
  if (!confirm('确认删除该登记？\n' + d.fmt + '（' + d.name + '）' + extra)) return;
  fm.op.value = 'del'; fm.orig.value = d.mac;
  fm.submit();
}
function macPanel(id) {
  var ops = document.getElementById('ops_panel');
  var conf = document.getElementById('conf_panel');
  if (!ops || !conf) return;
  if (id === 'ops') {
    var show = ops.style.display === 'none';
    ops.style.display = show ? '' : 'none';
    conf.style.display = 'none';
  } else if (id === 'conf') {
    var show2 = conf.style.display === 'none';
    conf.style.display = show2 ? '' : 'none';
    ops.style.display = 'none';
  } else {
    ops.style.display = 'none';
    conf.style.display = 'none';
  }
  if (id && (ops.style.display === '' || conf.style.display === ''))
    document.getElementById('macform_card').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function macVlanReq() {
  var rs = document.getElementById('region_sel');
  var vi = document.getElementById('vlan_input');
  var star = document.getElementById('vlan_star');
  if (!rs || !vi) return;
  var wired = (rs.value === 'A区有线' || rs.value === 'B区有线' || rs.value === 'C区有线');
  vi.required = wired;
  if (star) star.style.display = wired ? '' : 'none';
}
document.addEventListener('DOMContentLoaded', macVlanReq);
function macReset() {
  var fm = document.getElementById('macform');
  fm.op.value = 'add'; fm.orig.value = '';
  fm.mac.readOnly = false; fm.mac.style.color = ''; fm.mac.value = '';
  ['name', 'dept', 'post', 'dev_type', 'vlan', 'note'].forEach(function (k) { fm[k].value = ''; });
  fm.region.value = '无线'; macVlanReq();
  document.getElementById('mac_submit').textContent = '提交登记';
  document.getElementById('mac_cancel').style.display = 'none';
}
"""


@app.route("/mac", methods=["GET", "POST"])
def mac_view():
    """MAC 地址登记：查询 / 登记 / 修改 / 删除（操作可选实时推送；日报每天 9 点统一汇总）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）", "error")
        return redirect(url_for("home"))
    u = current_user() or {}
    by = u.get("display_name") or u.get("username") or "-"

    if request.method == "POST":
        if not can_write("switch"):
            abort(403)
        op = (request.form.get("op") or "add").strip()
        want_push = request.form.get("push") == "1"
        f = {k: (request.form.get(k) or "").strip() for k in ("mac",) + MAC_FIELDS}
        orig = mac_key(request.form.get("orig") or "")
        raw_mac = f["mac"]

        if op in ("add", "edit") and not mac_key(raw_mac):
            flash("MAC 格式不正确：请填写完整 12 位十六进制 MAC，支持"
                  " b496-918e-63b7 / B4:96:91:8E:63:B7 / b496918e63b7 等写法"
                  "（注意字母 O 常被误写成 0）", "error")
            return redirect(url_for("mac_view"))

        if op == "del":
            row = q("SELECT * FROM mac_registry WHERE mac=%s", (orig,), one=True)
            if not row:
                flash("未找到该 MAC 的登记记录（可能已被删除）", "error")
            else:
                ex("DELETE FROM mac_registry WHERE mac=%s", (row["mac"],))
                sync_ok, sync_txt = mac_sync.apply_change(
                    "del", row["mac"],
                    region_new=str(row.get("region") or ""), vlan=row.get("vlan"), cf=conf())
                if not sync_ok:
                    push_fail_notify("交换机配置下发失败（MAC 删除）",
                                     "### ⚠️ MAC 联动交换机配置删除失败\n\n"
                                     "- **MAC**：%s\n- **区域**：%s\n"
                                     "- **明细**：%s\n- **操作人**：%s"
                                     % (row["mac_fmt"], row.get("region") or "-",
                                        sync_txt[:300], by))
                _mac_log("del", row["mac"], row["mac_fmt"], row["name"],
                         "删除登记（原使用人 %s / %s）；配置:%s"
                         % (row["name"], row["dept"] or "-", sync_txt[:300]),
                         want_push, by)
                _audit("mac_del", "%s %s" % (row["name"], row["mac_fmt"]), row["mac_fmt"], True)
                if want_push:
                    ok, err = _mac_push_op("del", row["mac_fmt"],
                                           {"name": row["name"], "dept": row["dept"],
                                            "dev_type": row["dev_type"],
                                            "region": row["region"]}, by)
                    flash("🗑 已删除 %s（%s）%s；设备配置：%s" % (
                        row["name"], row["mac_fmt"], "，钉钉已推送" if ok
                        else "，⚠ 钉钉推送失败：%s" % err, sync_txt))
                else:
                    flash("🗑 已删除 %s（%s），未推送钉钉（计入每天 9:00 日报）；设备配置：%s"
                          % (row["name"], row["mac_fmt"], sync_txt))
            return redirect(url_for("mac_view"))

        key = (mac_key(raw_mac) or orig) if (op == "edit" and orig) else mac_key(f["mac"])
        if not key:
            flash("MAC 写法无法识别：请形如 AA-BB-CC-DD-EE-FF / AA:BB:CC:DD:EE:FF 或"
                  "连续 12 位十六进制（注意字母 O 常被误写成 0）", "error")
        elif not f["name"]:
            flash("使用人（登记人）必填", "error")
        elif (f["region"] if f["region"] in MAC_REGIONS else "") in ("A区有线", "B区有线", "C区有线") and not (f["vlan"] or "").strip():
            flash("选择有线区域（A区/B区/C区）时 VLAN 必填", "error")
        else:
            macf = ":".join(key[i:i + 2] for i in range(0, 12, 2)).upper()
            if op == "edit":
                mac_changed = key != orig
                if mac_changed:
                    dup = q("SELECT mac_fmt, name, dept FROM mac_registry WHERE mac=%s",
                            (key,), one=True)
                    if dup:
                        flash("新 MAC %s 已登记（使用人 %s / %s）——一个 MAC 只登记一条，"
                              "请先删除那条登记或换一个 MAC" % (dup["mac_fmt"], dup["name"],
                                                          dup["dept"] or "-"),
                              "error")
                        return redirect(url_for("mac_view"))
                row = q("SELECT * FROM mac_registry WHERE mac=%s", (orig,), one=True)
                if not row:
                    flash("该 MAC 不存在，无法修改（可能已被删除）", "error")
                else:
                    changed = []
                    if mac_changed:
                        changed.append(("MAC", row["mac_fmt"], macf))
                    for k in MAC_FIELDS:
                        old_v = str(row.get(k) or "")
                        new_v = f[k] if (k != "region" or f["region"] in MAC_REGIONS) else ""
                        if old_v != new_v:
                            changed.append((MAC_FIELD_CN[k], old_v or "（空）", new_v or "（空）"))
                    if not changed and row.get("conflict"):
                        ex("UPDATE mac_registry SET names=%s, conflict=0 WHERE mac=%s",
                           (f["name"], orig))
                        _mac_log("edit", key, macf, f["name"],
                                 "归一登记人，清除转手冲突（原：%s）" % (row.get("names") or "-"),
                                 bool(f.get("push")), by)
                        flash("✅ 已归一登记人为「%s」，清除转手冲突" % f["name"])
                        return redirect(url_for("mac_view"))
                    if not changed:
                        flash("没有字段变化，未做修改")
                    else:
                        ex("""UPDATE mac_registry SET mac=%s, mac_fmt=%s, name=%s, names=%s, dept=%s,
                              post=%s, dev_type=%s, region=%s, vlan=%s, note=%s, conflict=0 WHERE mac=%s""",
                           (key, macf, f["name"], f["name"], f["dept"], f["post"], f["dev_type"],
                            f["region"] if f["region"] in MAC_REGIONS else "",
                            f["vlan"], f["note"][:200], orig))
                        summary = "；".join("%s:%s→%s" % cnd for cnd in changed)
                        old_region = str(row.get("region") or "")
                        new_region = f["region"] if f["region"] in MAC_REGIONS else ""
                        if mac_changed:
                            # MAC 变更：先在新 MAC 上加新区域配置（保证在线），再删旧 MAC 的旧配置
                            sync_ok1, t1 = mac_sync.apply_change(
                                "add", key, region_new=new_region, vlan=f["vlan"], cf=conf())
                            sync_ok2, t2 = mac_sync.apply_change(
                                "del", orig, region_new=old_region, vlan=row.get("vlan"), cf=conf())
                            sync_ok = sync_ok1 and sync_ok2
                            sync_txt = t1 + "；" + t2
                        else:
                            sync_ok, sync_txt = mac_sync.apply_change(
                                "edit", key, region_new=new_region, region_old=old_region, vlan=f["vlan"],
                                cf=conf())
                        if not sync_ok:
                            push_fail_notify("交换机配置下发失败（MAC 修改）",
                                             "### ⚠️ MAC 联动交换机配置下发失败\n\n"
                                             "- **MAC**：%s\n- **区域**：%s → %s\n"
                                             "- **明细**：%s\n- **操作人**：%s"
                                             % (macf, old_region or "-", new_region or "-",
                                                sync_txt[:300], by))
                        if mac_changed or new_region != old_region:
                            summary += "；配置:" + sync_txt[:300]
                        _mac_log("edit", key, macf, f["name"], summary, want_push, by)
                        _audit("mac_edit", "%s %s" % (f["name"], macf), summary, True)
                        if want_push:
                            ok, err = _mac_push_op("edit", macf, f, by, changed=changed)
                            flash("✅ 已保存修改（%d 处变更）%s；设备配置：%s" % (
                                len(changed), "，钉钉已推送" if ok
                                else "，⚠ 钉钉推送失败：%s" % err, sync_txt))
                        else:
                            flash("✅ 已保存修改（%d 处变更），未推送钉钉（计入每天 9:00 日报）；设备配置：%s"
                                  % (len(changed), sync_txt))
            else:
                dup = q("SELECT mac_fmt, name, dept FROM mac_registry WHERE mac=%s",
                        (key,), one=True)
                if dup:
                    flash("该 MAC 已登记：%s（使用人 %s / %s）——一个 MAC 只登记一条，"
                          "如需变更请用列表里的「✏️ 修改」" % (dup["mac_fmt"], dup["name"],
                                                      dup["dept"] or "-"), "error")
                else:
                    ex("""INSERT INTO mac_registry
                          (mac, mac_fmt, name, names, dept, post, dev_type, region, vlan,
                           note, source, conflict)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'手工录入',0)""",
                       (key, macf, f["name"], f["name"], f["dept"], f["post"],
                        f["dev_type"], f["region"] if f["region"] in MAC_REGIONS else "",
                        f["vlan"], f["note"][:200]))
                    sync_ok, sync_txt = mac_sync.apply_change(
                        "add", key,
                        region_new=f["region"] if f["region"] in MAC_REGIONS else "", vlan=f["vlan"],
                        cf=conf())
                    if not sync_ok:
                        push_fail_notify("交换机配置下发失败（MAC 登记）",
                                         "### ⚠️ MAC 联动交换机配置下发失败\n\n"
                                         "- **MAC**：%s\n- **区域**：%s\n"
                                         "- **明细**：%s\n- **操作人**：%s"
                                         % (macf, f["region"] or "-", sync_txt[:300], by))
                    _mac_log("add", key, macf, f["name"],
                             "新增登记（%s / %s）；配置:%s"
                             % (f["dept"] or "-", f["dev_type"] or "-", sync_txt[:300]),
                             want_push, by)
                    _audit("mac_add", "%s %s" % (f["name"], macf),
                           json.dumps(f, ensure_ascii=False), True)
                    if want_push:
                        ok, err = _mac_push_op("add", macf, f, by)
                        flash("✅ 已登记：%s（%s）%s；设备配置：%s" % (
                            f["name"], macf, "，钉钉已推送" if ok
                            else "，⚠ 钉钉推送失败：%s" % err, sync_txt))
                    else:
                        flash("✅ 已登记：%s（%s），未推送钉钉（计入每天 9:00 日报）；设备配置：%s"
                              % (f["name"], macf, sync_txt))
            return redirect(url_for("mac_view"))

    kw = (request.args.get("kw") or "").strip()
    region = (request.args.get("region") or "").strip()
    try:
        per = int(request.args.get("per") or "50")
    except ValueError:
        per = 50
    per = per if per in (50, 100, 500, 1000) else 50
    try:
        pg = max(1, int(request.args.get("page") or "1"))
    except ValueError:
        pg = 1
    where, args = [], []
    if kw:
        like = "%" + kw + "%"
        where.append("(name LIKE %s OR dept LIKE %s OR mac_fmt LIKE %s OR mac LIKE %s "
                     "OR dev_type LIKE %s OR note LIKE %s OR vlan LIKE %s OR post LIKE %s)")
        args += [like] * 8
    if region:
        where.append("region=%s")
        args.append(region)
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    total_f = q("SELECT COUNT(*) AS c FROM mac_registry %s" % wsql, tuple(args), one=True)["c"]
    pages = max(1, (total_f + per - 1) // per)
    pg = min(pg, pages)
    off = (pg - 1) * per
    rows = q("SELECT mac, mac_fmt, name, dept, post, dev_type, region, vlan, note, conflict, "
             "source, updated_at FROM mac_registry %s "
             "ORDER BY updated_at DESC, name LIMIT %%s OFFSET %%s" % wsql,
             tuple(args) + (per, off))
    total, n_add, n_edit, n_del, cf_n, by_region = mac_stats()
    # 卡片明细数据：今日操作 + 转手冲突
    try:
        # ⚠ 不要用 DATE_FORMAT(created_at,'%H:%i')：% 会被 pymysql 当占位符
        #   （q() 里 execute(sql, args or ()) 传了空元组仍会做 % 格式化）→ 抛异常，
        #   被下面的 except 吞掉后明细恒为空（2026-11-18 踩过：今天明明操作了交换机，
        #   「今日操作明细」却显示"今天还没有操作"）。直接从 datetime 字符串切 HH:MM。
        ops_rows = q("SELECT op, mac_fmt, name, summary, pushed, by_user, "
                     "SUBSTRING_INDEX(created_at, ' ', 2) AS tm FROM mac_op_log "
                     "WHERE created_at>=CURDATE() ORDER BY id DESC LIMIT 200")
    except Exception:
        ops_rows = []
    conf_rows = q("SELECT mac, mac_fmt, name, names, dept, post, dev_type, region, vlan, note FROM mac_registry "
                  "WHERE conflict=1 ORDER BY name LIMIT 200")

    reg_txt = " · ".join("%s %s" % (r["region"] or "未分区", r["c"]) for r in by_region)
    kpi = ("<div class='kpi'>"
           "<div class='card' style='cursor:pointer' onclick=\"macPanel('')\" "
           "title='点击收起明细'>"
           "<div class='sub'>登记总数</div><div class='big'>%d</div>"
           "<div class='muted'>《MAC地址登记列表》全量 + 手工录入</div></div>"
           "<div class='card' style='cursor:pointer' onclick=\"macPanel('ops')\" "
           "title='点击查看今日操作明细'>"
           "<div class='sub'>今日新增 / 修改 / 删除 ▾</div>"
           "<div class='big'>%d / %d / %d</div>"
           "<div class='muted'>点击展开明细 ｜ 每天 9:00 机器人推日报汇总</div></div>"
           "<div class='card' style='cursor:pointer' onclick=\"macPanel('conf')\" "
           "title='点击查看转手冲突清单'>"
           "<div class='sub'>转手冲突 ▾</div><div class='big'>%d</div>"
           "<div class='muted'>点击展开清单 ｜ 同一 MAC 登记过多名使用人</div></div>"
           "<div class='card'><div class='sub'>区域分布</div><div class='big'>%d</div>"
           "<div class='muted'>%s</div></div></div>") % (
        total, n_add, n_edit, n_del, cf_n, len(by_region), _e(reg_txt))

    add_form = ""
    if can_write("switch"):
        ropts = "".join("<option value='%s'%s>%s</option>" % (r, " selected" if r == "无线" else "", r) for r in MAC_REGIONS)
        add_form = ("<div class='card' id='macform_card'><h3 style='margin:0 0 10px'>"
                    "📝 登记 / 修改 / 删除 "
                    "<span class='muted' style='font-size:12px;font-weight:normal'>"
                    "（点列表里的 ✏️ 可带入修改，MAC 地址也可直接改（换网卡 / 录错时）；"
                    "操作是否推送钉钉由下方勾选决定，每天 9:00 另有日报汇总）</span></h3>"
                    "<form id='macform' method='post' class='cfg' style='padding:14px'>"
                    "<input type='hidden' name='op' value='add'>"
                    "<input type='hidden' name='orig' value=''>"
                    "<div class='frm' style='grid-template-columns:repeat(auto-fit,minmax(180px,1fr))'>"
                    "<div><label>MAC 地址 *（b496-918e-63b7，冒号 / 连写也可以）</label>"
                    "<input name='mac' required placeholder='b496-918e-63b7' "
                    "title='支持 b496-918e-63b7 / B4:96:91:8E:63:B7 / 连续 12 位十六进制'></div>"
                    "<div><label>使用人 *</label><input name='name' required></div>"
                    "<div><label>部门</label><input name='dept'></div>"
                    "<div><label>岗位</label><input name='post'></div>"
                    "<div><label>设备类型</label><input name='dev_type' list='dev_type_opts' placeholder='笔记本 / 手机…'><datalist id='dev_type_opts'><option value='笔记本'></option><option value='手机'></option><option value='台式机'></option><option value='其他'></option></datalist></div>"
                    "<div><label>区域</label><select name='region' id='region_sel' onchange='macVlanReq()'>"
                    "<option value=''>（未分区）</option>%s</select></div>"
                    "<div><label>VLAN<span id='vlan_star' style='color:#e5534b'> *</span></label><input name='vlan' id='vlan_input'></div>"
                    "<div><label>备注</label><input name='note'></div>"
                    "</div>"
                    "<div style='display:flex;gap:14px;align-items:center;flex-wrap:wrap'>"
                    "<label style='display:flex;gap:6px;align-items:center;font-size:12.5px;"
                    "color:#8fb4dd;margin:12px 0 0'>"
                    "<input type='checkbox' name='push' value='1' style='width:auto'>"
                    "同步推送钉钉（不勾选则只记入每天 9:00 日报）</label>"
                    "<button type='submit' id='mac_submit' style='margin-top:10px'>提交登记</button>"
                    "<button type='button' id='mac_cancel' class='btn-danger' "
                    "style='margin-top:10px;display:none' onclick='macReset()'>取消编辑</button>"
                    "</div></form></div>") % ropts

    ropts2 = "".join("<option value='%s'%s>%s</option>" % (r, " selected" if r == region else "", r)
                     for r in MAC_REGIONS)
    # 部门下拉：从现有登记去重（导出可按部门筛）
    depts = [r["dept"] for r in q("SELECT DISTINCT dept FROM mac_registry "
                                  "WHERE dept IS NOT NULL AND dept<>'' ORDER BY dept")]
    dept_opts = "".join("<option value='%s'>%s</option>" % (_e(d), _e(d)) for d in depts)
    search = ("<div class='card'><form method='get' "
              "style='display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end'>"
              "<div style='flex:1;min-width:220px'><label>关键字（姓名 / 部门 / MAC / 设备 / 备注）</label>"
              "<input name='kw' value='%s' placeholder='如：张三 / 开发部 / A4:97'></div>"
              "<div><label>区域</label><select name='region'><option value=''>全部</option>%s</select></div>"
              "<button type='submit' class='btn-sm' style='margin-bottom:2px'>查询</button>"
              "<a class='btn-sm' href='/mac' style='margin-bottom:2px'>重置</a></form>"
              # —— 导出区（独立表单，不分页、导出全部匹配记录）——
              "<form method='get' action='/mac/export' id='mac_export_form' "
              "style='display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;"
              "margin-top:10px;padding-top:10px;border-top:1px solid rgba(255,255,255,.08)'>"
              "<input type='hidden' name='kw' value='%s'>"
              "<div><label>📤 导出格式</label><select name='fmt'>"
              "<option value='xlsx'>Excel（.xlsx）</option>"
              "<option value='json'>JSON（.json）</option></select></div>"
              "<div><label>部门</label><select name='dept'><option value=''>全部部门</option>%s</select></div>"
              "<div><label>区域</label><select name='region'><option value=''>全部区域</option>%s</select></div>"
              "<button type='submit' class='btn-sm' style='margin-bottom:2px'>导出</button>"
              "<span class='muted' style='font-size:12px;margin-bottom:4px'>"
              "按当前关键字 + 所选部门/区域导出全部匹配记录（不受分页限制）</span>"
              "</form></div>") % (
        _e(kw), ropts2, _e(kw), dept_opts, ropts2)

    # —— 明细块（点卡片展开）——
    OP_CN2 = {"add": "新增", "edit": "修改", "del": "删除"}
    # tm 来自 SUBSTRING_INDEX(created_at,' ',2)，形如 "2026-11-18 11:42:14"；
    # 只显示 HH:MM（与原来的 DATE_FORMAT('%H:%i') 一致），在 Python 侧切，不碰 SQL 的 %
    def _hhmm(v):
        t = str(v or "")
        return t[11:16] if len(t) >= 16 and t[10] == " " else t[:5]
    ops_trs = "".join(
        "<tr><td class='muted'>%s</td><td>%s</td><td><b>%s</b></td><td>%s</td>"
        "<td class='muted'>%s</td><td class='muted'>%s</td><td class='muted'>%s</td></tr>" % (
            _e(_hhmm(r["tm"])), OP_CN2.get(r["op"], r["op"]), _e(r["mac_fmt"]), _e(r["name"]),
            _e(r["summary"] or "-"), "✅ 已推送" if r["pushed"] else "—", _e(r["by_user"] or "-"))
        for r in ops_rows)
    ops_panel = ("<div class='card' id='ops_panel' style='display:none'>"
                 "<h3 style='margin:0 0 8px'>🕐 今日操作明细%s</h3>"
                 "<table><thead><tr><th>时间</th><th>操作</th><th>MAC</th><th>使用人</th>"
                 "<th>变更/说明</th><th>实时推送</th><th>操作人</th></tr></thead><tbody>%s"
                 "</tbody></table></div>") % (
        ("（%d 条，最多显示 200 条）" % len(ops_rows)) if len(ops_rows) >= 200
        else ("（%d 条）" % len(ops_rows)) if ops_rows else "（今天还没有操作）",
        ops_trs or "<tr><td colspan='7' class='muted'>今天暂无操作</td></tr>")
    def _conf_btn(r):
        if not can_write("switch"):
            return ""
        dj = json.dumps({"mac": r["mac"], "dash": "-".join(r["mac"][i:i + 4] for i in (0, 4, 8)),
                         "fmt": r["mac_fmt"], "name": r["name"], "dept": r["dept"], "post": r["post"],
                         "dev": r["dev_type"], "region": r["region"], "vlan": r["vlan"], "note": r["note"]})
        return ("<button type='button' class='btn-sm' data-dj='%s' onclick='macEdit(this)' "
                "title='修正为唯一使用人'>✏️</button>" % dj)
    conf_trs = "".join(
        "<tr><td><b>%s</b></td><td>%s</td><td class='muted'>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            _e(r["mac_fmt"]), _e(r["name"]), _e(r["names"]), _e(r["dept"]), _e(r["region"]),
            _conf_btn(r))
        for r in conf_rows)
    conf_panel = ("<div class='card' id='conf_panel' style='display:none'>"
                  "<h3 style='margin:0 0 8px'>⚠️ 转手冲突清单（%d 条）</h3>"
                  "<div class='muted' style='margin-bottom:6px'>同一 MAC 历史上被登记给多名使用人；"
                  "「使用人」为当前主登记人，全部登记人见右列。</div>"
                  "<table><thead><tr><th>MAC</th><th>使用人</th><th>全部登记人</th>"
                  "<th>部门</th><th>区域</th><th>操作</th></tr></thead><tbody>%s</tbody></table></div>") % (
        len(conf_rows), conf_trs or "<tr><td colspan='6' class='muted'>无</td></tr>")

    # —— 分页条 ——
    qb = []
    if kw:
        qb.append("kw=" + urllib.parse.quote(kw))
    if region:
        qb.append("region=" + urllib.parse.quote(region))
    qs = "&".join(qb)

    def _plink(n_):
        return "/mac?" + (qs + "&page=%d" % n_ if qs else "page=%d" % n_)
    lo_, hi_ = max(1, pg - 3), 1
    hi_ = min(pages, lo_ + 6)
    lo_ = max(1, hi_ - 6)
    btns = []
    if pg > 1:
        btns.append("<a class='btn-sm' href='%s'>‹ 上一页</a>" % _plink(pg - 1))
    for n_ in range(lo_, hi_ + 1):
        on = " style='background:rgba(18,183,255,.24);color:#fff'" if n_ == pg else ""
        btns.append("<a class='btn-sm' href='%s'%s>%d</a>" % (_plink(n_), on, n_))
    if pg < pages:
        btns.append("<a class='btn-sm' href='%s'>下一页 ›</a>" % _plink(pg + 1))
    per_sel = "".join("<option value='%d'%s>%d 条/页</option>" % (
        n_, " selected" if n_ == per else "", n_) for n_ in (50, 100, 500, 1000))
    pager = ("<div class='card' style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>"
             "<span class='muted'>共 %d 条 / %d 页</span>%s"
             "<form method='get' style='display:flex;gap:6px;align-items:center;margin-left:auto'>"
             "<input type='hidden' name='kw' value='%s'><input type='hidden' name='region' value='%s'>"
             "<label class='muted' style='font-size:12px'>每页</label>"
             "<select name='per' onchange='this.form.submit()'>%s</select></form></div>") % (
        total_f, pages, "".join(btns), _e(kw), _e(region), per_sel)

    writable = can_write("switch")
    trs = []
    for r in rows:
        ts = str(r.get("updated_at") or "")[5:16]
        conf_tag = (" <span class='pill' style='background:rgba(255,193,7,.14);color:#ffc107'"
                    " title='同一 MAC 历史上登记过多名使用人'>转手</span>") if r["conflict"] else ""
        act = ""
        if writable:
            dj = json.dumps({"mac": r["mac"],
                             "dash": "-".join(r["mac"][i:i + 4] for i in (0, 4, 8)),
                             "fmt": r["mac_fmt"], "name": r["name"],
                             "dept": r["dept"], "post": r["post"], "dev": r["dev_type"],
                             "region": r["region"], "vlan": r["vlan"], "note": r["note"]})
            act = ("<td><div class='act' style='white-space:nowrap'>"
                   "<button type='button' class='btn-sm' data-dj='%s' onclick='macEdit(this)' "
                   "title='修改该登记'>✏️</button> "
                   "<button type='button' class='btn-sm btn-danger' data-dj='%s' "
                   "onclick='macDel(this)' title='删除该登记'>🗑</button></div></td>"
                   % (dj, dj))
        trs.append(
            "<tr><td><b>%s</b></td><td>%s%s</td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td class='muted'>%s</td><td class='muted'>%s</td>"
            "<td class='muted'>%s</td>%s</tr>" % (
                _e(r["mac_fmt"]), _e(r["name"]), conf_tag, _e(r["dept"]),
                _e(r["post"]), _e(r["dev_type"]), _e(r["region"]), _e(r["vlan"]),
                _e(r["note"]), "手工录入" if r["source"] == "手工录入" else "登记表", ts, act))
    ncol = 11 if writable else 10
    table = ("<div class='card'><div class='muted' style='margin-bottom:6px'>本页 %d 条 / 共 %d 条"
             "</div><table><thead><tr><th>MAC</th><th>使用人</th><th>部门</th><th>岗位</th>"
             "<th>设备</th><th>区域</th><th>VLAN</th><th>备注</th><th>来源</th><th>更新</th>%s"
             "</tr></thead><tbody>%s</tbody></table></div>") % (
        len(rows), total_f,
        "<th style='width:96px'>操作</th>" if writable else "",
        "".join(trs) or "<tr><td colspan='%d' class='muted'>没有匹配的记录</td></tr>" % ncol)

    body = ("<h2>📒 MAC 地址登记</h2>" + kpi + add_form + search + ops_panel + conf_panel +
            table + pager +
            (("<script>" + MAC_PAGE_JS + "</script>") if writable else "") +
            "<div class='hintbox'>权限：交换机<b>可读</b>账号可查询，<b>可修改</b>账号才能登记/修改/删除；"
            "操作是否实时推送钉钉由表单里的勾选决定（默认不推），每天 <b>9:00</b> 机器人会推送日报"
            "（统计 + 当天全部新增/修改/删除明细）。Webhook 与加签密钥在 "
            "<a href='/config'>配置 → 钉钉机器人</a> 里维护。</div>")
    return page("MAC 地址登记", body, "mac")


@app.route("/mac/export")
def mac_export():
    """MAC 登记导出：Excel(xlsx) / JSON，支持按部门、区域、关键字筛选（全量不分页）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）", "error")
        return redirect(url_for("home"))

    fmt = (request.args.get("fmt") or "xlsx").lower()
    dept = (request.args.get("dept") or "").strip()
    region = (request.args.get("region") or "").strip()
    kw = (request.args.get("kw") or "").strip()

    where, args = [], []
    if kw:
        like = "%" + kw + "%"
        where.append("(name LIKE %s OR dept LIKE %s OR mac_fmt LIKE %s OR mac LIKE %s "
                     "OR dev_type LIKE %s OR note LIKE %s OR vlan LIKE %s OR post LIKE %s)")
        args += [like] * 8
    if region:
        where.append("region=%s")
        args.append(region)
    if dept:
        where.append("dept=%s")
        args.append(dept)
    wsql = ("WHERE " + " AND ".join(where)) if where else ""

    rows = q("SELECT mac, mac_fmt, name, dept, post, dev_type, region, vlan, note, "
             "source, conflict, updated_at FROM mac_registry %s "
             "ORDER BY region, dept, name, mac_fmt" % wsql, tuple(args))

    u = current_user() or {}
    by = u.get("display_name") or u.get("username") or "-"
    _audit("mac_export", "dept=%s region=%s kw=%s fmt=%s" % (dept or "-", region or "-", kw or "-", fmt),
           "导出 %d 条" % len(rows))

    # 文件名（带筛选标识，便于留存）
    parts = []
    if dept:
        parts.append(dept)
    if region:
        parts.append(region)
    if kw:
        parts.append(kw)
    tag = "_".join(parts).replace("/", "_").replace("\\", "_")[:40]
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    base = "MAC地址登记" + ("_" + tag if tag else "") + "_" + stamp

    if fmt == "json":
        data = [{
            key: ("" if r.get(key) is None else
                  (str(r.get(key)) if key in ("updated_at", "source") else r.get(key)))
            for key, _cn in MAC_EXPORT_COLS
        } for r in rows]
        payload = json.dumps({
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "filters": {"dept": dept, "region": region, "kw": kw},
            "count": len(data),
            "records": data,
        }, ensure_ascii=False, indent=2)
        resp = Response(payload, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''%s.json" % urllib.parse.quote(base)
        return resp

    # 默认 xlsx
    headers = [cn for _key, cn in MAC_EXPORT_COLS]
    body_rows = []
    for r in rows:
        line = []
        for key, _cn in MAC_EXPORT_COLS:
            v = r.get(key)
            if key == "conflict":
                v = "是" if v else ""
            elif v is None:
                v = ""
            line.append(str(v))
        body_rows.append(line)
    xlsx = _build_xlsx(headers, body_rows)
    resp = Response(xlsx, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''%s.xlsx" % urllib.parse.quote(base)
    return resp


# --------------------------------------------------------------------------
# 设备管理（按类型分表单 + 真正接入监控）
#
# 每种类型只显示该类型需要录入的字段；新增后会调用 mon_provision 把设备写进
# 对应采集器的配置并重启服务，做到「录入即接入」：
#   交换机 → /opt/h3c-monitor/conf/devices.json + 重启 h3c-exporter
#   服务器 → /opt/h3c-monitor/conf/bmc.json      + 重启 bmc-exporter
#   展厅 → 门户产品级 / 另一台采集机抓取，仅登记台账（页面有明确提示）
# --------------------------------------------------------------------------
FIELD_SPECS = {
    "switch": [
        {"k": "host", "label": "管理 IP", "req": True, "ph": "如 198.51.100.24",
         "hint": "写入采集器 devices.json 的 ip（SNMP 采集地址）"},
        {"k": "model", "label": "型号", "ph": "如 S5048PV6-EI"},
        {"k": "role", "label": "角色", "ph": "如 办公接入交换机"},
        {"k": "location", "label": "位置", "ph": "如 A区-网络机柜1"},
        {"k": "community", "label": "SNMP community", "ph": "留空则沿用 devices.json 里的全局值（默认 public）"},
        {"k": "login", "label": "登录方式", "type": "select",
         "opts": [("ssh", "SSH"), ("telnet", "Telnet")],
         "hint": "供 AI 中台做配置下发/自愈使用"},
        {"k": "user", "label": "设备用户名", "ph": "可选"},
        {"k": "pwd", "label": "设备密码", "type": "password", "ph": "可选，仅写入采集器配置，不存平台库"},
    ],
    "server": [
        {"k": "host", "label": "BMC 带外 IP", "req": True, "ph": "如 192.0.2.96",
         "hint": "BMC/iDRAC/iLO 的地址（Redfish 采集目标）"},
        {"k": "name", "label": "主机名", "req": True, "ph": "如 sby-db-02"},
        {"k": "vendor", "label": "厂商", "req": True, "type": "select",
         "opts": [("dell", "Dell iDRAC"), ("huawei", "华为 iBMC"), ("hpe", "HPE iLO"),
                  ("inspur", "浪潮"), ("lenovo", "联想"), ("other", "其它")]},
        {"k": "model", "label": "型号", "ph": "如 Dell PowerEdge R740"},
        {"k": "role", "label": "角色", "ph": "如 数据库服务器"},
        {"k": "location", "label": "位置", "ph": "如 服务器A03机柜"},
        {"k": "user", "label": "BMC 用户名", "req": True, "ph": "如 root / Administrator"},
        {"k": "pwd", "label": "BMC 密码", "req": True, "type": "password"},
        {"k": "bmc_ip_legacy", "label": "旧 BMC 地址", "ph": "可选（历史遗留地址）"},
        {"k": "sn", "label": "序列号 SN", "ph": "可选"},
    ],
    "ac": [
        {"k": "code", "label": "设备编码 deviceCode", "req": True, "ph": "门户里的设备编码",
         "hint": "必须与示例云门户中的设备编码一致，才可能被采集到"},
        {"k": "name", "label": "显示名称", "req": True, "ph": "如 空调风柜-3F"},
        {"k": "product", "label": "所属产品", "ph": "如 空调风柜",
         "hint": "该产品需已在 ac-monitor 的 targets 中，否则采不到"},
        {"k": "location", "label": "位置", "ph": "如 3F 空调机房"},
    ],
    "exhibition": [
        {"k": "code", "label": "屏标识 slug", "req": True, "ph": "采集机上报用的 target，如 right2",
         "hint": "采集机按这个标识上报，系统内部保存，一般不需要改动"},
        {"k": "name", "label": "显示名称", "req": True, "ph": "如 左侧-屏幕17"},
        {"k": "host", "label": "VNC 主机", "ph": "如 192.0.2.30"},
        {"k": "location", "label": "位置", "ph": "如 展厅左侧"},
    ],
}
# 类型 → 采集通道说明（新增表单顶部提示）
DOMAIN_PROV_HINT = {
    "switch": "填入管理 IP 后写入采集器 devices.json 并重启 h3c-exporter，"
              "约 1 个采集周期（默认 2 分钟）后即可在分类页看到该交换机的 CPU/内存/端口等指标。",
    "server": "填入 BMC 地址与凭据后写入 bmc.json 并重启 bmc-exporter，"
              "随后可看到整机健康、温度、风扇、磁盘、功耗等 Redfish 指标。",
    "ac": "空调是<b>门户产品级</b>采集（ac-monitor 登录示例云门户抓取），"
          "无法按单台设备接入采集器，此处仅做台账登记；该设备若出现在已配置的产品里会被自动采到。",
    "exhibition": "展厅画面由<b>另一台采集机 162.170</b> 的巡检程序抓取上报，"
                  "平台无法直接接入；此处先登记台账，需在该机 config.json 的 targets 里加 VNC 才会出图。",
}
EXTRA_KEYS = {"vendor": "厂商", "model": "型号", "community": "community", "login": "登录方式",
              "user": "用户名", "sn": "序列号", "product": "所属产品",
              "bmc_ip_legacy": "旧BMC地址", "host": "地址", "location": "位置", "role": "角色"}

# 巡检检测项 → 中文（与采集机 monitor_detect.TYPE_LABEL 口径一致）
WATCH_KIND_CN = {
    "no_page": "黑屏/无信号",
    "blank": "空白页",
    "login": "登录页",
    "crash": "崩溃页",
    "low_content": "内容缺失",
    "big_change": "画面变化",
    "fullscreen": "误入全屏",
    "scroll": "滑动测试",
    "capture_fail": "截图失败",
    "scroll_stuck": "滑动失效",
}

# 编辑表单里的「监控内容」勾选项定义。
#   key    : 采集机 config.json 里对应的字段
#   basic  : 基础检测项（黑屏/空白/登录/崩溃/内容缺失）——任何屏都开着，
#            采集端没有独立开关，只能通过「告警类型白名单」控制是否告警
#   switch : 采集端有独立开关的检测项（画面变化 / 全屏 / 滑动测试）
# 顺序即表单里的展示顺序。
WATCH_CHECK_ITEMS = [
    {"k": "no_page", "cn": "黑屏/无信号", "basic": True,
     "tip": "整屏纯黑或接近纯黑"},
    {"k": "blank", "cn": "空白页", "basic": True,
     "tip": "页面纯色 / 大面积留白"},
    {"k": "login", "cn": "登录页", "basic": True,
     "tip": "出现用户名密码输入框"},
    {"k": "crash", "cn": "崩溃页", "basic": True,
     "tip": "浏览器报错 / 崩溃提示"},
    {"k": "low_content", "cn": "内容缺失", "basic": True,
     "tip": "相对历史基线内容明显变少"},
    {"k": "big_change", "cn": "画面变化", "switch": "change_alert",
     "tip": "对比上一轮，变化超阈值"},
    {"k": "fullscreen", "cn": "误入全屏", "switch": "fullscreen_check",
     "tip": "页面进了全屏（应为窗口模式）"},
    {"k": "scroll", "cn": "滑动测试", "switch": "scroll",
     "tip": "定时滚动页面自检（会真实滚动）"},
    {"k": "capture_fail", "cn": "截图失败", "basic": True,
     "tip": "VNC 抓图失败"},
]


def _watch_check_state(d) -> dict:
    """读出该屏「各检测项当前是否开启」，用于编辑表单的勾选初值。

    基础检测项（basic）没有独立开关，只能看它是否在告警白名单里：
      * 采集机没配 alert_kinds → 全部告警 → 基础项全勾
      * 配了 alert_kinds → 只有白名单内的会告警 → 按白名单勾
    有独立开关的（画面变化/全屏/滑动）直接看采集机推来的 checks。
    """
    w = _watch_of(d)
    checks = set(w.get("checks") or [])
    ak = w.get("alert_kinds")
    ak_set = set(ak) if isinstance(ak, list) and ak else None
    st = {}
    for it in WATCH_CHECK_ITEMS:
        k = it["k"]
        if it.get("basic"):
            # 无白名单 → 全部告警；白名单为空列表 → 都不告警
            if ak_set is None:
                st[k] = True
            else:
                st[k] = k in ak_set
        elif it.get("switch") == "scroll":
            st[k] = bool(w.get("scroll_times"))
        else:
            st[k] = k in checks
    return st


def _watch_of(d) -> dict:
    """读出采集机推送的「监控内容」，解析失败当空。"""
    raw = None
    try:
        raw = d.get("watch_json")
    except Exception:
        raw = None
    if not raw:
        return {}
    if isinstance(raw, (dict, list)):
        return raw if isinstance(raw, dict) else {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _watch_cell(d) -> str:
    """「监控内容」单元格：把该屏实际开启的检测项 + 自愈策略列成标签。"""
    w = _watch_of(d)
    if not w:
        return "<span class='muted'>-</span>"
    chips = []
    for k in (w.get("checks") or []):
        chips.append(f"<span class='tag'>{_e(WATCH_KIND_CN.get(k, k))}</span>")
    st = w.get("scroll_times") or []
    if st:
        chips.append(f"<span class='tag'>滑动测试 {'/'.join(str(x) for x in st)}</span>")
    if not chips:
        return "<span class='muted'>-</span>"
    out = "".join(chips)
    # 告警白名单 / 自动恢复 / 备注放在 title 里（悬停可见），不撑表格宽度
    bits = []
    ak = w.get("alert_kinds") or []
    if ak:
        bits.append("仅告警：" + "、".join(WATCH_KIND_CN.get(k, k) for k in ak))
    rf = w.get("refresh") or []
    if rf:
        bits.append("自动刷新：" + "、".join(WATCH_KIND_CN.get(k, k) for k in rf))
    ck = w.get("click") or []
    if ck:
        bits.append("点击自愈：" + "、".join(WATCH_KIND_CN.get(k, k) for k in ck))
    if w.get("resolution"):
        bits.append("分辨率 " + str(w["resolution"]))
    if w.get("ocr") is False:
        bits.append("已关闭 OCR")
    for n in (w.get("notes") or []):
        bits.append(str(n))
    title = f" title=\"{_e('；'.join(bits))}\"" if bits else ""
    return f"<div{title}><div class='wchips'>{out}</div></div>"


def _extra_of(domain, f) -> dict:
    """把类型特有字段（不含密码）存进 extra_json，用于展示接入参数。"""
    out = {}
    for spec in FIELD_SPECS.get(domain, []):
        k = spec["k"]
        if k in ("pwd",):
            continue
        v = (f.get(k) or "").strip()
        if v:
            out[k] = v
    return out


def _watch_checkboxes(d) -> str:
    """编辑表单里的「监控内容」勾选组（仅展厅大屏域有意义）。

    分两组：
      ① 异常检测与告警 —— 基础检测项（黑屏/空白/登录/崩溃/内容缺失/截图失败）
         采集端始终在检测，这里勾选的是「要不要为它发告警」（对应 alert_kinds 白名单）
      ② 专项检测开关 —— 画面变化 / 误入全屏 / 滑动测试，采集端有独立开关
    """
    st = _watch_check_state(d)
    dis = "" if is_admin() else " disabled"

    def items(keys):
        out = []
        for it in WATCH_CHECK_ITEMS:
            if it["k"] not in keys:
                continue
            on = st.get(it["k"])
            cls = "chkitem on" if on else "chkitem"
            out.append(
                "<label class='%s' title='%s'>"
                "<input type='checkbox' name='watch_%s' value='1'%s%s>"
                "<span>%s</span></label>"
                % (cls, _e(it.get("tip") or ""), it["k"],
                   " checked" if on else "", dis, _e(it["cn"])))
        return "".join(out)

    basic_keys = [it["k"] for it in WATCH_CHECK_ITEMS if it.get("basic")]
    switch_items = [it for it in WATCH_CHECK_ITEMS if it.get("switch")]
    switch_keys = [it["k"] for it in switch_items]

    # 专项开关：滑动测试还需要时间点。
    # 时间输入框始终渲染（外层 hidden 控制显隐），前端随勾选实时切换，
    # 这样勾上「滑动测试」立刻能填时间点，不必刷新页面。
    w = _watch_of(d)
    tm = w.get("scroll_times") or []
    scroll_times = (
        "<span class='scroll-times'%s>"
        "<input type='text' name='watch_scroll_times' value='%s' "
        "placeholder='滑动测试时间点，如 09:30,13:00' "
        "style='width:210px;margin-left:8px'%s>"
        "<span class='muted' style='margin-left:6px'>时间点（逗号分隔，24 小时制）</span>"
        "</span>"
        % ("" if st.get("scroll") else " style='display:none'",
           _e(",".join(str(x) for x in tm)), dis))

    return (
        "<div class='chkgroup'>"
        "<div class='glabel'>① 异常检测与告警</div>"
        "<div class='ghint'>勾选 = 检测到该类异常时发送钉钉告警；不勾 = 仍会检测并记录到报表，"
        "但不告警。崩溃页与黑屏建议保持勾选。</div>"
        "<div class='chkgrid'>%s</div></div>"
        "<div class='chkgroup'>"
        "<div class='glabel'>② 专项检测开关</div>"
        "<div class='ghint'>这几项在采集端有独立开关，关闭后巡检完全不做这项检测。</div>"
        "<div class='chkgrid'>%s</div>%s</div>"
        % (items(basic_keys), items(switch_keys), scroll_times))


def _dev_form(dom, d=None):
    d = d or {}
    dis = "" if is_admin() else "disabled"
    fields = []
    for spec in FIELD_SPECS.get(dom, []):
        k = spec["k"]
        cur = str(d.get(k, "") or "")
        label = spec["label"] + (" *" if spec.get("req") else "")
        if spec.get("type") == "select":
            opts = "".join(f"<option value='{v}' {'selected' if cur == v else ''}>{t}</option>"
                           for v, t in spec["opts"])
            inp = f"<select name='{k}' {dis}>{opts}</select>"
        else:
            itype = "password" if spec.get("type") == "password" else "text"
            inp = (f"<input type='{itype}' name='{k}' value='{_e(cur)}' "
                   f"placeholder='{_e(spec.get('ph', ''))}' {dis}>")
        hint = (f"<div class='muted' style='font-size:11px'>{_e(spec['hint'])}</div>"
                if spec.get("hint") else "")
        fields.append(f"<div><label>{label}</label>{inp}{hint}</div>")
    # 展厅大屏：加「监控内容」勾选组（采集机推送的当前生效值作为初值）
    if dom == "exhibition" and d.get("id"):
        fields.append(_watch_checkboxes(d))
    return f"<div class='frm'>{''.join(fields)}</div>"


def _prov_panel() -> str:
    st = prov.provision_status()
    if not st.get("enabled"):
        return ("<div class='hintbox'>⚠️ <b>设备接入功能未启用</b>：conf/config.json 里 "
                "<code>provision.enabled</code> 为 false，新增设备只会登记台账，不会写入采集器。</div>")
    h3c = (f"✅ 可写（{st['h3c_count']} 台）" if st["h3c_ok"]
           else f"❌ 不可用（{_e(st.get('h3c_path'))}）")
    bmc = (f"✅ 可写（{st['bmc_count']} 台）" if st["bmc_ok"]
           else f"❌ 不可用（{_e(st.get('bmc_path'))}）")
    return (f"<div class='hintbox'>接入通道：交换机 → h3c-exporter {h3c}　|　"
            f"服务器 → bmc-exporter {bmc}<br>"
            f"新增/删除交换机或服务器时，平台会自动改采集器配置并重启对应服务"
            f"（<b>重启会中断该 exporter 数秒</b>，Prometheus 会短暂抓取失败，属正常）。</div>")


# ---- 区域 → 交换机组分配（MAC 登记 / 钉钉 C区 联动下发的目标）-----------------
REGION_CONF_PATH = os.path.join(BASE_DIR, "conf", "region_switches.json")
WIRED_REGIONS = ("A区有线", "B区有线", "C区有线")


def region_switch_config() -> dict:
    """读取区域→交换机组配置（与 mac_sync.get_region_switches 同源）。"""
    try:
        with open(REGION_CONF_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {r: [str(x).strip() for x in (d.get(r) or []) if str(x).strip()]
                    for r in WIRED_REGIONS}
    except Exception:
        pass
    # 文件不存在 → 从 mac_sync 的内置默认
    try:
        import mac_sync
        return {r: list(mac_sync.DEFAULT_REGION_SWITCHES.get(r, [])) for r in WIRED_REGIONS}
    except Exception:
        return {r: [] for r in WIRED_REGIONS}


def _region_panel() -> str:
    """交换机 tab 的「区域分配」配置卡片。"""
    cfg = region_switch_config()
    all_sw = q("SELECT host, name, location FROM device WHERE domain='switch' "
               "AND enabled=1 AND host<>'' ORDER BY host")
    cards = []
    for region in WIRED_REGIONS:
        cur = cfg.get(region, [])
        opts = []
        for d in all_sw:
            ip = d["host"]
            sel = " selected" if ip in cur else ""
            label = "%s（%s）" % (ip, (d.get("name") or "")[:18])
            opts.append(f"<option value='{_e(ip)}'{sel}>{_e(label)}</option>")
        # 当前不在设备表里的历史 IP 也要保留为选项，避免保存时丢失
        for ip in cur:
            if not any(d["host"] == ip for d in all_sw):
                opts.append(f"<option value='{_e(ip)}' selected>{_e(ip)}（历史配置）</option>")
        cards.append(
            "<div><label>%s（%d 台）</label>"
            "<select name='%s' multiple size='6' style='min-width:230px'>%s</select>"
            "<div class='muted' style='font-size:11px'>Ctrl/⌘ 多选；不选则该区域不下发交换机</div>"
            "</div>" % (region, len(cur), region, "".join(opts)))
    can = can_write("switch")
    submit = ("<button type='submit' style='margin-top:10px'>保存区域分配</button>" if can
              else "<div class='hintbox'>⚠️ 需要交换机「可修改」权限才能配置</div>")
    return (
        "<details class='addbox'%s><summary>🗺️ 区域交换机分配"
        "<span class='tag'>MAC 登记 / 钉钉选有线区域时下发到这些交换机</span></summary>"
        "<div class='muted' style='margin-bottom:8px'>"
        "这里决定「A区有线 / B区有线 / C区有线」各对应哪些交换机。"
        "MAC 登记页手工登记、以及钉钉「个人设备网络接入申请」审批选了对应区域时，"
        "都会把 MAC 配置下发到所勾选的交换机（保存后立即生效，无需重启）。</div>"
        "<form class='cfg' method='post' action='/devices/regions/save'>"
        "<div class='frm' style='grid-template-columns:repeat(auto-fit,minmax(240px,1fr))'>%s</div>"
        "%s</form></details>"
        % (" open" if can else "", "".join(cards), submit))


@app.route("/devices/regions/save", methods=["POST"])
@admin_required
def devices_regions_save():
    """保存区域→交换机组分配（写 conf/region_switches.json）。"""
    if not can_write("switch"):
        abort(403)
    cfg = {}
    for region in WIRED_REGIONS:
        vals = request.form.getlist(region)
        # 去重保序，过滤空白
        seen, ips = set(), []
        for v in vals:
            v = str(v or "").strip()
            if v and v not in seen:
                seen.add(v)
                ips.append(v)
        cfg[region] = ips
    os.makedirs(os.path.dirname(REGION_CONF_PATH), exist_ok=True)
    bak = ""
    if os.path.exists(REGION_CONF_PATH):
        bak = REGION_CONF_PATH + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            import shutil
            shutil.copy(REGION_CONF_PATH, bak)
        except Exception:
            bak = ""
    tmp = REGION_CONF_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, REGION_CONF_PATH)
    except Exception as e:
        flash("保存失败：%s" % e, "error")
        return redirect(url_for("devices_view", dom="switch"))
    u = current_user() or {}
    _audit("region_switches_save", "区域交换机分配",
           json.dumps(cfg, ensure_ascii=False), True)
    total = sum(len(v) for v in cfg.values())
    flash("✅ 区域交换机分配已保存（共 %d 台配置，立即生效）%s"
          % (total, "；备份 " + os.path.basename(bak) if bak else ""))
    return redirect(url_for("devices_view", dom="switch"))


@app.route("/devices")
@admin_required
def devices_view():
    dom = request.args.get("dom") or ""
    edit_id = request.args.get("edit") or ""
    if dom and dom not in DOMAIN_CN:
        dom = ""
    sql = """SELECT d.*, s.status, s.last_seen FROM device d
             LEFT JOIN device_status s ON s.device_id=d.id"""
    args = []
    if dom:
        sql += " WHERE d.domain=%s"
        args.append(dom)
    sql += " ORDER BY d.domain, d.sort_order, d.id"
    devs = q(sql, args)
    edit_dev = q("SELECT * FROM device WHERE id=%s", (edit_id,), one=True) if edit_id else None

    addbox = ""
    nop = ("<div class='hintbox'>⚠️ 你没有「%s」类设备的修改权限"
           "（管理员可在「账号管理」里按域开通）。</div>")
    if edit_dev:
        if can_write(edit_dev["domain"]):
            edom = edit_dev["domain"]
            hint = DOMAIN_PROV_HINT.get(edom, "")
            addbox = (f"<details class='addbox' open><summary>✏️ 编辑设备：{_e(edit_dev['name'])}"
                      f"<span class='tag'>id={edit_dev['id']} · {DOMAIN_CN[edom]}</span></summary>"
                      f"<div class='muted' style='margin-bottom:10px'>{hint}</div>"
                      f"<form class='cfg' method='post' action='/devices/update'>"
                      f"<input type='hidden' name='id' value='{edit_dev['id']}'>"
                      f"<input type='hidden' name='domain' value='{edom}'>"
                      f"{_dev_form(edom, edit_dev)}"
                      f"<button type='submit'>保存修改</button>"
                      f"<a class='btn-sm' style='margin-left:8px' href='/devices?dom={edom}'>取消</a>"
                      f"</form></details>")
        else:
            addbox = nop % DOMAIN_CN[edit_dev["domain"]]
    elif dom:
        if can_write(dom):
            hint = DOMAIN_PROV_HINT.get(dom, "")
            addbox = (f"<details class='addbox' open><summary>➕ 新增{DOMAIN_CN[dom]}设备</summary>"
                      f"<div class='muted' style='margin-bottom:10px'>{hint}</div>"
                      f"<form class='cfg' method='post' action='/devices/add'>"
                      f"<input type='hidden' name='domain' value='{dom}'>"
                      f"{_dev_form(dom)}"
                      f"<input type='hidden' name='sort_order' value='120'>"
                      f"<button type='submit' onclick=\"this.form._act.value='add'\">新增并接入监控</button>"
                      f"<button type='submit' class='btn-sm' style='margin-left:8px' "
                      f"onclick=\"this.form._act.value='test'\">仅测试连通性</button>"
                      f"<input type='hidden' name='_act' value='add'>"
                      f"</form></details>")
        else:
            addbox = nop % DOMAIN_CN[dom]
    else:
        wr = [k for k in DOMAIN_CN if can_write(k)]
        if wr:
            links = "　".join(
                f"<a class='btn-sm' href='/devices?dom={k}'>{DOMAIN_ICON[k]} 新增{v}</a>"
                for k, v in DOMAIN_CN.items() if k in wr)
            addbox = (f"<div class='addbox'><b>➕ 新增设备</b>"
                      f"<div class='muted' style='margin:6px 0 10px'>先选择设备类型，"
                      f"表单会只显示该类型需要录入的信息（仅显示你有修改权限的类型）</div>"
                      f"{links}</div>")

    tabs = (f"<div class='tabs'><a href='/devices' class='{'' if dom else 'on'}'>全部</a>"
            + "".join(f"<a href='/devices?dom={k}' class='{'on' if dom == k else ''}'>"
                      f"{DOMAIN_ICON[k]} {v}</a>" for k, v in DOMAIN_CN.items()) + "</div>")

    # 「监控内容」列只对展厅大屏有意义（交换机/服务器/空调没有这套巡检检测项），
    # 全部视图里保留该列（展厅行有值、其它域为 -），单域视图下只在展厅域显示。
    show_watch = (dom in ("", "exhibition"))
    watch_th = "<th>监控内容</th>" if show_watch else ""
    # 非展厅域没有这一列内容，但仍要输出一个空 <td>，保证表头与数据行列数一致
    watch_td = "<td class='c-watch'>%s</td>" if show_watch else "<td></td>"

    rows = []
    for d in devs:
        st = d["status"] or "unknown"
        src_cn = "采集器" if (d.get("source") or "auto") == "auto" else "手工"
        extra = {}
        try:
            extra = json.loads(d["extra_json"]) if d["extra_json"] else {}
        except Exception:
            extra = {}
        # 只展示「不是表格列」的接入参数，避免与 地址/角色/位置 列重复
        _skip = {"host", "role", "location", "name", "code"}
        _pairs = [f"{EXTRA_KEYS.get(k, k)}:{_e(v)}"
                  for k, v in extra.items() if k not in _skip and v]
        etxt = " · ".join(_pairs[:3])
        act = ""
        if can_write(d["domain"]):
            vncbtn = (f"<a class='btn-sm' href='/vnc/{d['id']}' target='_blank' "
                      f"title=\"在新标签页打开该屏的网页 VNC 控制台\">VNC 直连</a>"
                      if d["domain"] == "exhibition" and d.get("host") else "")
            act = (
                f"<div class='act'>{vncbtn}"
                f"<a class='btn-sm' href='/devices?{'dom=' + dom + '&' if dom else ''}"
                f"edit={d['id']}'>编辑</a>"
                f"<form method='post' action='/devices/toggle'>"
                f"<input type='hidden' name='id' value='{d['id']}'>"
                f"<button class='btn-sm {'btn-ok' if not d['enabled'] else ''}' type='submit'>"
                f"{'启用' if not d['enabled'] else '停用'}</button></form>"
                f"<form method='post' action='/devices/delete' "
                f"onsubmit=\"return confirm('确认删除设备「{_e(d['name'])}」？\\n"
                f"该设备会同时从采集器配置中移除，其状态、历史指标与告警记录一并删除，不可恢复。')\">"
                f"<input type='hidden' name='id' value='{d['id']}'>"
                f"<button class='btn-sm btn-danger' type='submit'>删除</button></form></div>")
        # 长名称（采集机上报的原始描述，常带 IP 与业务路径）截断显示，
        # 悬停看全文、点击可展开，避免行高参差。
        _nm = _e(d["name"])
        if len(d["name"] or "") > 18:
            _nm = ("<span class='nm-long' title='%s' data-full='%s' data-short='%s'>%s</span>"
                   % (_nm, _nm, _e(d["name"][:18] + "…"), _e(d["name"][:18] + "…")))
        rows.append(
            f"<tr><td class='c-name'>{_nm}{'' if d['enabled'] else '<span class=tag>已停用</span>'}"
            f"{f'<div class=muted>{etxt}</div>' if etxt else ''}</td>"
            f"<td class='col-ico'>{DOMAIN_ICON.get(d['domain'], '')} {DOMAIN_CN.get(d['domain'], d['domain'])}</td>"
            f"<td class='muted'>{_e(d['host'])}</td>"
            f"<td class='muted'>{_e(d['role'])}</td>"
            f"<td class='muted'>{_e(d['location'])}</td>"
            f"<td><span class='pill {STATUS_CLS.get(st, 'unk')}'>{STATUS_CN.get(st, st)}</span></td>"
            f"{(watch_td % _watch_cell(d)) if show_watch else watch_td}"
            f"<td><span class='tag'>{src_cn}</span></td>"
            f"<td class='muted'>{d['last_seen'].strftime('%m-%d %H:%M') if d['last_seen'] else '-'}</td>"
            f"<td class='c-act'>{act}</td></tr>")

    note = ("<div class='hintbox'><b>关于「采集器 / 手工」</b>：采集器维护的设备由 Prometheus / "
            "展厅上报自动创建；在网页里编辑过、或由网页新增的设备标记为「手工」，"
            "其名称、角色、位置等展示字段不会被采集器回写覆盖（采集照常）。</div>")
    _empty = ("<tr><td colspan=%d class='muted'>暂无设备</td></tr>" % (9 + (1 if show_watch else 0)))
    region_panel = _region_panel() if dom == "switch" else ""
    body = (f"<h2>设备管理（共 {len(devs)} 个{'' if not dom else ' · ' + DOMAIN_CN[dom]}）</h2>"
            f"{tabs}{addbox}{_prov_panel()}{region_panel}{note}"
            f"<table class='devtable'><thead><tr><th class='c-name'>名称</th><th>类型</th>"
            f"<th>地址</th><th>角色</th>"
            f"<th>位置</th><th>状态</th>{watch_th}<th>维护</th><th>最近采集</th>"
            f"<th>操作</th></tr></thead>"
            f"<tbody>{''.join(rows) or _empty}</tbody></table>")
    return page("设备管理", body, "devices")


@app.route("/devices/add", methods=["POST"])
@admin_required
def devices_add():
    f = request.form
    domain = (f.get("domain") or "").strip()
    if domain not in DOMAIN_CN:
        flash("请先选择设备类型", "error")
        return redirect(url_for("devices_view"))
    if not can_write(domain):
        abort(403)
    back = url_for("devices_view", dom=domain)

    # 仅测试连通性（不落库、不接入）
    if (f.get("_act") or "") == "test":
        ok, msg = prov.test_conn(domain, dict(f))
        flash(("✅ 连通性测试通过：" if ok else "❌ 连通性测试未通过：") + msg,
              "" if ok else "error")
        return redirect(back)

    code = (f.get("code") or "").strip() or (f.get("host") or "").strip()
    name = (f.get("name") or "").strip() or code
    host = (f.get("host") or "").strip()
    # 重复检查放在必填校验之前：地址已存在时直接提示改用「编辑」，体验更好
    if code and q("SELECT id FROM device WHERE domain=%s AND code=%s",
                  (domain, code), one=True):
        flash(f"该类型下标识码「{code}」已存在，请改用「编辑」", "error")
        return redirect(back)
    missing = [s["label"] for s in FIELD_SPECS.get(domain, [])
               if s.get("req") and not (f.get(s["k"]) or "").strip()]
    if not code:
        missing.append("标识码/管理地址")
    if missing:
        flash("以下必填项未填写：" + "、".join(missing), "error")
        return redirect(back)

    # ① 先接进监控（写采集器配置 + 重启服务）
    ok, msg = prov.provision_add(domain, dict(f))
    # ② 再落平台台账
    try:
        ex("""INSERT INTO device (domain, code, name, host, role, location, enabled,
                                  sort_order, source, extra_json)
              VALUES (%s,%s,%s,%s,%s,%s,1,%s,'manual',%s)""",
           (domain, code, name, host, (f.get("role") or "").strip(),
            (f.get("location") or "").strip(), int(f.get("sort_order") or 120),
            json.dumps(_extra_of(domain, f), ensure_ascii=False)))
    except Exception as e:
        flash(f"台账写入失败：{e}", "error")
        return redirect(back)
    flash(f"「{name}」已登记并提交接入：{msg}")
    if not ok:
        flash("注意：写入采集器/重启服务时出错，设备已登记但可能未真正接入，请看上面提示", "error")
    cache_bump("device")
    return redirect(back)


@app.route("/devices/update", methods=["POST"])
@admin_required
def devices_update():
    f = request.form
    did = int(f.get("id") or 0)
    domain = (f.get("domain") or "").strip()
    back = url_for("devices_view", dom=domain if domain in DOMAIN_CN else "")
    if not did or domain not in DOMAIN_CN:
        flash("参数不完整", "error")
        return redirect(url_for("devices_view"))
    if not can_write(domain):
        abort(403)
    old = q("SELECT * FROM device WHERE id=%s", (did,), one=True)
    if not old:
        flash("设备不存在", "error")
        return redirect(back)
    code = (f.get("code") or "").strip() or (f.get("host") or "").strip()
    name = (f.get("name") or "").strip() or code
    host = (f.get("host") or "").strip()
    if not code:
        flash("标识码/管理地址不能为空", "error")
        return redirect(back)
    dup = q("SELECT id FROM device WHERE domain=%s AND code=%s AND id<>%s",
            (domain, code, did), one=True)
    if dup:
        flash(f"该类型下标识码「{code}」已被其它设备占用", "error")
        return redirect(back)

    # 标识码（=IP）变了：先把旧地址从采集器摘掉
    if old["code"] != code and old["domain"] in prov.PROVISIONABLE:
        prov.provision_remove(old["domain"], old["code"])
    # 同步到采集器（交换机/服务器）
    ok, msg = prov.provision_add(domain, dict(f))
    # 展厅大屏：「监控内容」勾选项 → 下发到采集机 config.json
    watch_note = ""
    if domain == "exhibition":
        watch_note = _save_watch_cfg(f, old)

    try:
        ex("""UPDATE device SET domain=%s, code=%s, name=%s, host=%s, role=%s, location=%s,
              enabled=%s, sort_order=%s, source='manual', extra_json=%s WHERE id=%s""",
           (domain, code, name, host, (f.get("role") or "").strip(),
            (f.get("location") or "").strip(),
            1 if f.get("enabled", "1") == "1" else 0, int(f.get("sort_order") or 100),
            json.dumps(_extra_of(domain, f), ensure_ascii=False), did))
    except Exception as e:
        flash(f"保存失败：{e}", "error")
        return redirect(back)
    flash(f"设备「{name}」已更新；{msg}" + watch_note)
    if not ok:
        flash("注意：同步到采集器时出错，请看上面提示", "error")
    return redirect(back)


@app.route("/devices/toggle", methods=["POST"])
@admin_required
def devices_toggle():
    did = int(request.form.get("id") or 0)
    d = q("SELECT domain, enabled FROM device WHERE id=%s", (did,), one=True)
    if d and not can_write(d["domain"]):
        abort(403)
    if did and d:
        ex("UPDATE device SET enabled = 1 - enabled WHERE id=%s", (did,))
        flash("设备启停状态已切换（停用只影响平台统计与展示，不改采集器）")
    return redirect(url_for("devices_view", dom=(d or {}).get("domain", "")))


@app.route("/devices/delete", methods=["POST"])
@admin_required
def devices_delete():
    did = int(request.form.get("id") or 0)
    d = q("SELECT * FROM device WHERE id=%s", (did,), one=True)
    if not d:
        return redirect(url_for("devices_view"))
    if not can_write(d["domain"]):
        abort(403)
    # 先从采集器摘掉，避免一直轮询已删除的设备
    ok, msg = prov.provision_remove(d["domain"], d["code"])
    ex("DELETE FROM screenshot WHERE device_id=%s", (did,))
    ex("DELETE FROM alert_event WHERE device_id=%s", (did,))
    ex("DELETE FROM device WHERE id=%s", (did,))
    flash(f"设备「{d['name']}」已删除；{msg}")
    if not ok:
        flash("注意：从采集器移除时出错，请看上面提示", "error")
    cache_bump("device")
    return redirect(url_for("devices_view", dom=d["domain"]))


# --------------------------------------------------------------------------
# DNS 管理（BIND @ 内网 DNS 服务器，写操作走 SSH + dnsedit，仅 dns 域权限）
# --------------------------------------------------------------------------
def dns_audit_log(action, zone, name, rtype, old, new, ok, msg):
    try:
        who = current_user()["username"] if current_user() else "-"
        ex("""INSERT INTO dns_audit (username, zone, action, name, rtype,
                                     old_value, new_value, ok, message)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
           (who, zone, action, name, rtype, old or "", new or "",
            1 if ok else 0, (msg or "")[:500]))
    except Exception as e:
        print("[dns_audit] %s" % e, flush=True)


DNS_RTYPE_OPTS = ("A", "AAAA", "CNAME", "TXT", "MX", "NS", "PTR", "SRV")


# ---------------- 展厅大屏 VNC 网页直连 ----------------
BROWSER_GUIDE_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>浏览器不支持 · IT统一运维平台</title><link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="icon" type="image/png" sizes="192x192" href="/favicon-192.png"><link rel="icon" type="image/x-icon" href="/favicon.ico" sizes="any"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#04122e"><style>
body{margin:0;background:#04122e;color:#d7e6f7;font:15px/1.8 -apple-system,
 "PingFang SC","Microsoft YaHei",sans-serif;display:flex;align-items:center;
 justify-content:center;min-height:100vh}
.box{max-width:560px;background:rgba(13,40,82,.8);border:1px solid rgba(41,201,255,.3);
 border-radius:14px;padding:28px 30px}
h2{margin:0 0 12px;color:#eaf6ff}
a.btn{display:inline-block;margin:14px 12px 0 0;padding:10px 22px;border-radius:8px;
 background:linear-gradient(135deg,#0e6fd8,#12b7ff);color:#fff;text-decoration:none;
 font-weight:600}
a.plain{color:#39c6ff;font-size:13px}
li{margin:6px 0}
</style></head><body><div class="box">
<h2>🖥️ 请使用 Google Chrome 打开 VNC 直连</h2>
<p>当前浏览器<b>不支持网页 VNC 控制台</b>所需的 WebSocket / ES6 能力。</p>
<p>两种解决方式：</p>
<ol>
<li><b>安装 Google Chrome</b>（推荐）：
  <a class="btn" href="https://www.google.cn/intl/zh-CN/chrome/" target="_blank">下载 Chrome（官方中国站）</a>
  <div class="hint">安装包约 90MB；如果打不开下载页，把本链接发给 IT 用可上网的电脑下载后拷贝安装。</div></li>
<li><b>使用系统自带的 Microsoft Edge</b>（同样基于 Chromium，无需安装）：
  直接从开始菜单打开 Edge，重新登录平台后点击「VNC 直连」即可。</li>
</ol>
<p class="plain"><a class="plain" href="/domain/exhibition">← 返回展厅大屏</a></p>
</div></body></html>"""


def _is_chromium_browser() -> bool:
    """UA 判断是否 Chromium 内核浏览器（Chrome / Edge / 国产 Chromium 壳均算）。"""
    ua = (request.headers.get("User-Agent") or "").lower()
    if "chromium" in ua or "chrome" in ua or "edg/" in ua or "edga" in ua or "edgios" in ua:
        # 排除伪装成 Chrome 的老 IE（一般不会发生，双保险）
        return "msie" not in ua
    return False


@app.route("/vnc/<int:did>")
@login_required
def vnc_direct(did):
    """打开某块展厅大屏的网页 VNC 控制台。

    需要展厅大屏修改权限。链路：浏览器 → noVNC(websockify 6080) → 常驻 Xvnc :90
    （203.0.113.1:5910，令牌 HMAC 2 小时）→ 其中的 RealVNC Viewer(Wine) → 该屏。
    因为屏幕只提供 RealVNC 私有认证（RA2/R129/R192），noVNC 无法直连，必须走桥接；
    进入后约 10~20 秒 RealVNC 会话建立完成即出现画面。
    浏览器自动检测：非 Chromium 内核（Chrome/Edge）会引导安装 Chrome。
    """
    if not can_write("exhibition"):
        abort(403)
    if not _is_chromium_browser():
        return BROWSER_GUIDE_HTML, 200, {"Cache-Control": "no-store"}
    d = q("SELECT host, name FROM device WHERE id=%s AND domain='exhibition'",
          (did,), one=True)
    if not d or not (d["host"] or "").strip():
        abort(404)
    host = d["host"].strip()
    # 桥接凭据（.vnc：含 RealVNC 凭据与服务器指纹）
    conf = os.path.join("/opt/mon-platform/vnc-conf", host + ".vnc")
    if not os.path.exists(conf):
        body = ("<h2>🖥️ %s — 网页 VNC 未配置</h2>"
                "<div class='card'>该屏（%s）还没有桥接凭据文件，无法建立网页直连。<br><br>"
                "<b>怎么办：</b>把该屏的 RealVNC Viewer 连接文件（.vnc）放到服务器 "
                "<code>/opt/mon-platform/vnc-conf/%s.vnc</code> 即可。</div>"
                "<p><a class='btn-sm' href='/domain/exhibition'>← 返回展厅大屏</a></p>"
                % (_e(d["name"]), _e(host), _e(host)))
        return page(d["name"], body, "exhibition")
    # 1) 异步启动桥接（在常驻 Xvnc :90 里拉起 RealVNC Viewer 连该屏）
    try:
        subprocess.Popen(["/opt/mon-platform/vnc_bridge.sh", host, "--async"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as e:
        flash("桥接启动失败：%s" % e, "error")
        return redirect(url_for("domain_view", dom="exhibition"))
    # 2) 令牌指向桥接显示（203.0.113.1:5910），浏览器连 noVNC → 该显示
    vcfg = FILE_CFG.get("vnc", {}) or {}
    wshost = vcfg.get("ws_host", "192.0.2.200")
    wsport = int(vcfg.get("ws_port", 6080))
    tok = mon_vncplugin.vnc_token(SECRET_KEY, "203.0.113.1", 5910,
                                  current_user()["username"], ttl=7200)
    from urllib.parse import quote as _uq
    url = (f"http://{wshost}:{wsport}/vnc.html?autoconnect=1"
           f"&host={wshost}&port={wsport}"
           f"&path=" + _uq("websockify?token=" + tok, safe="")
           + f"&title=" + _uq(d["name"]))
    return redirect(url)


@app.route("/dns")
@login_required
def dns_view():
    if not can_read("dns"):
        flash("该页面需要 DNS 管理权限（只读或可修改）")
        return redirect(url_for("home"))
    zone = request.args.get("zone") or ""
    zones, recs, err = [], [], ""
    try:
        zones = mon_dns.list_zones()
    except Exception as e:
        err = "无法连接 DNS 服务器（%s）：%s" % (mon_dns.server_label(), str(e)[:200])
    masters = [z for z in zones if z["type"] == "master" and z.get("file")]
    forwards = [z for z in zones if z["type"] == "forward"]
    if zone and zone not in [z["zone"] for z in masters]:
        zone = ""
    if zone:
        try:
            recs = mon_dns.zone_records(zone).get("records", [])
        except Exception as e:
            err = str(e)[:300]
    try:
        st = mon_dns.service_status()
    except Exception as e:
        st = {"active": False, "raw": str(e)[:120]}
    rw = can_write("dns") and not err
    audits = q("SELECT * FROM dns_audit ORDER BY id DESC LIMIT 30") if err == "" else []

    ztabs = "".join(
        f"<a href='/dns?zone={z['zone']}' class='{'on' if zone == z['zone'] else ''}'>"
        f"{_e(z['zone'])}</a>" for z in masters)
    fwnote = ""
    if forwards:
        fwnote = ("<div class='muted' style='margin:6px 0'>转发域（只透传，不落本机文件）："
                  + "、".join(_e(z["zone"]) for z in forwards) + "</div>")

    qbox = f"""<details class='addbox'><summary>🔎 解析查询（向 {mon_dns.server_label()} 发起 dig）</summary>
      <form method='post' action='/dns/query' class='cfg'>
        <input name='name' placeholder='如 itops.example.com' required>
        <select name='rtype'>{''.join(f'<option>{x}</option>' for x in DNS_RTYPE_OPTS)}</select>
        <button type='submit'>查询</button>
      </form></details>"""

    ebox = ""
    if zone and rw:
        opts = "".join(f"<option>{x}</option>" for x in DNS_RTYPE_OPTS)
        ebox = (f"<details class='addbox' open><summary>➕ 新增记录（zone：<b>{_e(zone)}</b>）</summary>"
                f"<form id='recform' class='cfg' method='post' action='/dns/add'>"
                f"<input type='hidden' name='zone' value='{_e(zone)}'>"
                f"<input type='hidden' name='old_value' id='f_old' value=''>"
                f"<div class='frm'>"
                f"<div><label>记录名 *<input name='name' id='f_name' required "
                f"placeholder='相对名，如 portal-dev；@ 代表本域'></label></div>"
                f"<div><label>类型<select name='rtype' id='f_type'>{opts}</select></label></div>"
                f"<div><label>值 *<input name='value' id='f_value' required placeholder='如 192.0.2.50'></label></div>"
                f"<div><label>TTL<input name='ttl' id='f_ttl' placeholder='默认继承 $TTL'></label></div>"
                f"</div>"
                f"<button type='submit' id='f_btn'>新增记录</button> "
                f"<button type='button' class='btn-sm' style='display:none' id='f_cancel' "
                f"onclick=\"recReset()\">取消编辑</button>"
                f"</form></details>")

    rows = []
    for r in recs:
        if rw:
            esc_name, esc_val = _e(r["owner"]), _e(r["value"])
            act = (f"<div class='act'>"
                   f"<button class='btn-sm' onclick=\"recEdit('{esc_name}','{r['type']}',"
                   f"'{esc_val}','{_e(zone)}')\">编辑</button>"
                   f"<form method='post' action='/dns/delete' "
                   f"onsubmit=\"return confirm('删除 {_e(r['owner'])} {r['type']} {_e(r['value'])} ？')\">"
                   f"<input type='hidden' name='zone' value='{_e(zone)}'>"
                   f"<input type='hidden' name='name' value='{esc_name}'>"
                   f"<input type='hidden' name='rtype' value='{r['type']}'>"
                   f"<input type='hidden' name='value' value='{esc_val}'>"
                   f"<button class='btn-sm btn-danger' type='submit'>删除</button></form></div>")
        else:
            act = ""
        rows.append(
            f"<tr data-k='{_e((r['owner'] + ' ' + r['type'] + ' ' + r['value']).lower())}'>"
            f"<td>{_e(r['owner'])}</td><td><span class='tag'>{r['type']}</span></td>"
            f"<td>{_e(r['value'])}</td><td class='muted'>{r['ttl'] or '-'}</td>"
            f"<td class='muted'>{r['line']}</td><td>{act}</td></tr>")

    filter_js = """
    <input id='q' placeholder='输入关键字过滤记录…' onkeyup='recFilter()'
      style='width:260px;padding:6px 10px;border:1px solid #d8dee9;border-radius:8px;margin:8px 0'>
    <script>
    function recFilter(){
      var k = document.getElementById('q').value.toLowerCase();
      var rows = document.querySelectorAll('tr[data-k]');
      rows.forEach(function(tr){ tr.style.display = tr.getAttribute('data-k').indexOf(k)>=0 ? '' : 'none'; });
    }
    function recEdit(name, type, value, zone){
      var f = document.getElementById('recform');
      if(!f){ return; }
      f.action = '/dns/update';
      document.getElementById('f_name').value = name;
      document.getElementById('f_type').value = type;
      document.getElementById('f_value').value = value;
      document.getElementById('f_old').value = value;
      document.getElementById('f_btn').textContent = '保存修改（原值 ' + value + '）';
      document.getElementById('f_cancel').style.display = '';
      f.scrollIntoView({behavior:'smooth'});
    }
    function recReset(){
      var f = document.getElementById('recform');
      f.action = '/dns/add';
      f.reset();
      document.getElementById('f_old').value = '';
      document.getElementById('f_btn').textContent = '新增记录';
      document.getElementById('f_cancel').style.display = 'none';
    }
    </script>"""

    st_pill = ("<span class='pill ok'>named 运行中</span>" if st.get("active")
               else "<span class='pill bad'>named 异常：" + _e(st.get("raw", "")) + "</span>")
    audit_rows = "".join(
        f"<tr><td class='muted'>{a['ts']}</td><td>{_e(a['username'])}</td>"
        f"<td>{_e(a['zone'])}</td><td><span class='tag'>{_e(a['action'])}</span></td>"
        f"<td>{_e(a['name'])} {_e(a['rtype'])} {_e(a['new_value'])}</td>"
        f"<td><span class='pill {'ok' if a['ok'] else 'bad'}'>{'成功' if a['ok'] else '失败'}</span></td>"
        f"<td class='muted'>{_e(a['message'])[:80]}</td></tr>"
        for a in (audits or []))

    _sync = mon_dns.last_sync()
    sync_pill = (f"<span class='pill ok'>🕒 上次同步 {_e(str(_sync['at']))}"
                 f"（{_sync['records']} 条）</span>" if _sync.get("at")
                 else "<span class='pill'>🕒 尚未同步</span>")
    sync_btn = (f"<form method='post' action='/dns/sync' style='display:inline'>"
                f"<button type='submit' class='btn-sm'>🔄 立即同步</button></form>"
                if can_write("dns") else "")
    body = f"""<h2>DNS 管理 <span class="muted" style="font-size:13px">BIND · {mon_dns.server_label()} · {st_pill} · {sync_pill} {sync_btn}</span></h2>
    {f"<div class='hintbox'>❌ {err}</div>" if err else ""}
    <div class='tabs'><a href='/dns' class='{'' if zone else 'on'}'>选择 zone ↓</a>{ztabs}</div>
    {fwnote}
    {qbox}{ebox}{filter_js}
    {f"<h3>记录（{_e(zone)} · {len(recs)} 条）</h3><table><thead><tr><th>名称</th><th>类型</th><th>值</th><th>TTL</th><th>行号</th><th>操作</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan=6 class=muted>无记录</td></tr>'}</tbody></table>" if zone else "<div class='hintbox'>从上方选择一个 master zone 查看与管理其记录。</div>"}
    <h3>变更审计（最近 30 条）</h3>
    <table><thead><tr><th>时间</th><th>操作人</th><th>zone</th><th>动作</th><th>记录</th><th>结果</th><th>说明</th></tr></thead>
    <tbody>{audit_rows or '<tr><td colspan=7 class=muted>暂无变更</td></tr>'}</tbody></table>"""
    return page("DNS 管理", body, "dns")


@app.route("/dns/sync", methods=["POST"])
@login_required
def dns_sync_now():
    """立即从 DNS 服务器同步全部 master zone 记录到快照，并记差异审计。"""
    if not can_write("dns"):
        abort(403)
    try:
        r = mon_dns.sync_snapshot()
        if r.get("first"):
            flash("首次同步完成：%d 个 zone / %d 条记录（已存档，未逐条记审计）"
                  % (r.get("zones", 0), r.get("records", 0)))
        else:
            flash("同步完成：%d 个 zone / %d 条记录，外部变更 %d 处（已记入变更审计）"
                  % (r.get("zones", 0), r.get("records", 0), r.get("changes", 0)))
    except Exception as e:                                      # noqa: BLE001
        flash("同步失败：%s" % str(e)[:200])
    return redirect(url_for("dns_view"))


@app.route("/dns/query", methods=["POST"])
@login_required
def dns_query_view():
    if not can_read("dns"):
        flash("需要「DNS 管理」的查看权限")
        return redirect(url_for("home"))
    name = (request.form.get("name") or "").strip()
    rtype = request.form.get("rtype") or "A"
    ans, err = [], ""
    try:
        r = mon_dns.dns_query(name, rtype)
        ans = r["answers"]
        if not ans:
            err = "无应答记录（或该域名未配置）"
    except Exception as e:
        err = str(e)[:300]
    lines = [f"### 🔎 {name} {rtype}", ""]
    lines += [f"- `{a}`" for a in ans] if ans else ([f"- {err}"] if err else [])
    return render_template_string(
        TPL, title="解析查询", body="<br>".join(lines).replace("\n", "<br>"),
        page="dns", css=CSS, platform=conf().get("platform_name", "IT统一运维平台"),
        domains=DOMAIN_CN, user=current_user(), roles=ROLE_CN)


@app.route("/dns/add", methods=["POST"])
@login_required
@perm_required("dns")
def dns_add():
    return _dns_write("add")


@app.route("/dns/update", methods=["POST"])
@login_required
@perm_required("dns")
def dns_update():
    return _dns_write("update")


@app.route("/dns/delete", methods=["POST"])
@login_required
@perm_required("dns")
def dns_delete():
    return _dns_write("delete")


def _dns_write(action):
    f = request.form
    zone = (f.get("zone") or "").strip()
    name = (f.get("name") or "").strip()
    rtype = (f.get("rtype") or "A").strip().upper()
    value = (f.get("value") or "").strip()
    old = (f.get("old_value") or "").strip()
    ttl = (f.get("ttl") or "").strip()
    back = url_for("dns_view", zone=zone)
    if not zone or not name or not rtype:
        flash("参数不完整", "error")
        return redirect(url_for("dns_view"))
    try:
        d = mon_dns.zone_edit(zone, action, name, rtype, value, old_value=old, ttl=ttl)
    except Exception as e:
        d = {"ok": False, "message": str(e)[:300]}
    dns_audit_log(action, zone, name, rtype, old, value,
                  bool(d.get("ok")), d.get("message", ""))
    if d.get("ok"):
        flash(f"DNS 记录已{ {'add':'新增','update':'修改','delete':'删除'}[action] }："
              f"{name} {rtype} {value}（zone：{zone}）")
        if d.get("dig"):
            flash("dig 复核：" + d["dig"][:200])
    else:
        flash("DNS 操作失败：" + (d.get("message") or "未知错误"), "error")
        if d.get("restored"):
            flash("zone 文件已自动还原，未影响解析服务", "error")
    return redirect(back)


# --------------------------------------------------------------------------
# 账号管理（仅管理员）
# --------------------------------------------------------------------------
def sync_daily_footer(username: str, password: str) -> None:
    """把只读账号的新密码同步到 conf/config.json 的 report_footer，
    保证钉钉日报页脚展示的账号密码与实际一致（否则改密后日报里就是旧密码）。"""
    try:
        rf = FILE_CFG.get("report_footer") or {}
        if not rf or rf.get("viewer_user") != username:
            return
        if rf.get("viewer_password") == password:
            return
        rf["viewer_password"] = password
        FILE_CFG["report_footer"] = rf
        tmp = CONF_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(FILE_CFG, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, CONF_PATH)
        try:
            os.chmod(CONF_PATH, 0o600)
        except Exception:
            pass
        print(f"[users] 日报页脚只读账号密码已同步：{username}", flush=True)
    except Exception as e:
        print(f"[users] 同步日报页脚账号失败：{e}", flush=True)


def _dd_bind_box() -> str:
    """账号管理页：钉钉绑定状态一览（管理员可解绑）。"""
    rows = q("""SELECT id, username, display_name, role, enabled, dingtalk_unionid,
                       dingtalk_nick, dingtalk_bound_at FROM mon_user ORDER BY id""")
    trs = ""
    n_bind = sum(1 for r in rows if r["dingtalk_unionid"])
    for r in rows:
        bound = bool(r["dingtalk_unionid"])
        st = ("<span class='pill ok'>✅ 已绑定 %s</span>"
              "<div class='muted' style='font-size:11px'>%s · %s</div>"
              % (_e(r["dingtalk_nick"] or "-"),
                 _e(str(r["dingtalk_bound_at"])[:19]),
                 _e((r["dingtalk_unionid"] or "")[:18] + "…"))) if bound else \
             "<span class='pill unk'>未绑定</span>"
        act = ("" if not bound else
               f"<form method='post' action='/users/dd_unbind' style='display:inline' "
               f"onsubmit=\"return confirm('确认解绑该账号的钉钉绑定？')\">"
               f"<input type='hidden' name='id' value='{r['id']}'>"
               f"<button class='btn-sm' type='submit'>解绑</button></form>")
        trs += (f"<tr><td>{_e(r['username'])}</td><td>{_e(r['display_name'] or '-')}</td>"
                f"<td>{_e(ROLE_CN.get(r['role'], r['role']))}</td><td>{st}</td>"
                f"<td class='act'>{act}</td></tr>")
    state = ("<span class='pill ok'>已启用</span>" if DD_ENABLED else
             "<span class='pill bad'>未启用</span>")
    return (
        "<h2>💬 钉钉账号绑定 " + state
        + f"<span class='muted' style='font-size:12px;margin-left:8px'>已绑定 {n_bind} / {len(rows)}"
          " 个账号</span></h2>"
        + "<div class='hintbox'>平台登录支持两种方式：<b>用户名+密码+验证码</b>，或 <b>钉钉扫码登录</b>。"
          "钉钉首次登录时，会按钉钉昵称自动匹配同名（显示名或用户名）的平台账号并绑定 unionId；"
          "匹配不到或匹配到多个时不会自动放行。<br>"
          "若钉钉登录按钮没出现或缺参数，请检查 <code>conf/config.json</code> 的 "
          "<code>dingtalk_login</code>（enabled / client_id / client_secret / redirect_uri），"
          "并在钉钉开放平台开通「扫码登录」、把 redirect_uri 域名加入回调白名单。</div>"
        + "<table><thead><tr><th style='width:14%'>用户名</th><th style='width:14%'>显示名</th>"
          "<th style='width:10%'>角色</th><th>钉钉绑定</th>"
          "<th style='width:10%'>操作</th></tr></thead><tbody>"
        + (trs or "<tr><td colspan=5 class='muted'>暂无账号</td></tr>") + "</tbody></table>")


def _perm_selects(cur_map=None) -> str:
    """逐模块权限下拉（无权限 / 只读 / 可修改）。"""
    cur_map = cur_map or {}
    out = []
    for k in PERM_KEYS:
        opts = "".join(
            "<option value='%s'%s>%s</option>"
            % (lv, " selected" if cur_map.get(k, "") == lv else "", PERM_LEVEL_CN[lv])
            for lv in PERM_LEVELS)
        out.append("<label class='ck'>%s <select name='perm_%s'>%s</select></label>"
                   % (PERM_CN[k], k, opts))
    return "".join(out)


def _collect_perms(form) -> str:
    """从表单读取各模块权限 -> 存储字符串。"""
    m = {}
    for k in PERM_KEYS:
        v = (form.get("perm_" + k) or "").strip().lower()
        if v in ("r", "w"):
            m[k] = v
    return fmt_perms(m)


def _perm_badges(raw) -> str:
    """列表用的权限徽标（无 r/w 的模块不显示）。"""
    m = parse_perms(raw)
    if not m:
        return "<span class='pill off'>无页面权限</span>"
    return " ".join("<span class='pill %s'>%s %s</span>"
                    % (PERM_LEVEL_CLS[m[k]], PERM_CN[k], PERM_LEVEL_CN[m[k]])
                    for k in PERM_KEYS if k in m)


def _mfa_badge(u):
    """账号列表里的 MFA 状态徽标 + 管理入口。"""
    try:
        _mfa_mod.ensure_tables()
        on = int(u.get("mfa_enabled") or 0) and bool(u.get("mfa_secret"))
        devs = _mfa_mod.trusted_devices(u["id"])
    except Exception:
        on, devs = False, []
    if on:
        badge = ("<span class='pill ok'>🔐 已启用</span>"
                 "<div class='muted' style='font-size:11px'>信任设备 %d/%d</div>"
                 % (len(devs), _mfa_mod.MAX_TRUSTED_DEVICES))
    else:
        badge = "<span class='pill unk'>未启用</span>"
    return badge + (" <a class='btn-sm' href='/mfa/%s'>管理</a>" % u["id"])


@app.route("/users")
@admin_required
def users_view():
    us = q("SELECT * FROM mon_user ORDER BY role, id")
    pedit_id = request.args.get("pedit") or ""
    rows = []
    for u in us:
        me = current_user() and u["id"] == current_user()["id"]
        pcn = ("<span class='pill ok'>全部功能 可修改</span>" if u["role"] == "admin"
               else _perm_badges(u["perms"]))
        plink = "" if u["role"] == "admin" else (
            " <a class='btn-sm' href='/users?pedit=%d'>设置</a>" % u["id"])
        rows.append(
            f"<tr><td>{_e(u['username'])}{'<span class=tag>当前登录</span>' if me else ''}</td>"
            f"<td>{_e(u['display_name'])}</td>"
            f"<td><span class='pill {'ok' if u['role']=='admin' else 'unk'}'>"
            f"{ROLE_CN.get(u['role'], u['role'])}</span></td>"
            f"<td class='muted'>{pcn}{plink}</td>"
            f"<td><span class='pill {'ok' if u['enabled'] else 'off'}'>"
            f"{'启用' if u['enabled'] else '停用'}</span></td>"
            f"<td class='muted'>{u['last_login'] or '从未登录'}</td>"
            f"<td>{_mfa_badge(u)}</td>"
            f"<td><form method='post' action='/users/dd_userid' style='display:flex;gap:4px'>"
            f"<input type='hidden' name='id' value='{u['id']}'>"
            f"<input name='dingtalk_userid' value=\"{_e(u.get('dingtalk_userid') or '')}\" "
            f"placeholder='钉钉userId' style='width:130px;padding:4px 8px;"
            f"border:1px solid #d8dee9;border-radius:6px;font-size:12px'>"
            f"<button class='btn-sm' type='submit'>保存</button></form></td>"
            f"<td><div class='act'>"
            f"<form method='post' action='/users/passwd'>"
            f"<input type='hidden' name='id' value='{u['id']}'>"
            f"<input name='password' placeholder='新密码(≥6位)' style='width:130px;padding:4px 8px;"
            f"border:1px solid #d8dee9;border-radius:6px;font-size:12px'>"
            f"<button class='btn-sm' type='submit'>重置密码</button></form>"
            f"<form method='post' action='/users/toggle'>"
            f"<input type='hidden' name='id' value='{u['id']}'>"
            f"<button class='btn-sm' type='submit'>{'停用' if u['enabled'] else '启用'}</button></form>"
            f"<form method='post' action='/users/delete' onsubmit=\"return confirm('确认删除账号 {_e(u['username'])}？')\">"
            f"<input type='hidden' name='id' value='{u['id']}'>"
            f"<button class='btn-sm btn-danger' type='submit' "
            f"{'disabled' if me else ''}>删除</button></form>"
            f"</div></td></tr>")

    perm_checks = _perm_selects()
    addbox = (f"""<details class='addbox'><summary>➕ 新增账号</summary>
      <form class='cfg' method='post' action='/users/add'><div class='frm'>
      <div><label>用户名 *<input name='username' placeholder="3-60 位字母数字._- 或纯中文昵称"></label></div>
      <div><label>显示名<input name='display_name' placeholder="如 张三（运维）；扫码登录按此名匹配钉钉昵称"></label></div>
      <div><label>初始密码 *<input name='password' placeholder="至少 6 位"></label></div>
      <div><label>角色<select name='role' onchange='permToggle(this)'>
        <option value='viewer'>普通用户（按下方逐模块授权）</option>
        <option value='admin'>管理员（全部权限）</option>
      </select></label></div></div>
      <div id='permbox' style='display:none'><div class='sub'>各功能页面权限
        （无权限 = 导航不显示；只读 = 只能查看；可修改 = 可查看并可操作）</div>
      {perm_checks}</div>
      <button type='submit'>新增账号</button></form></details>"""
            + """<script>
      function permToggle(sel){
        if (sel.value == 'admin') {
          document.getElementById('permbox').style.display = 'none';
        } else {
          document.getElementById('permbox').style.display = 'block';
        }
      }
      </script>""")
    pbox = ""
    if pedit_id:
        pu = q("SELECT * FROM mon_user WHERE id=%s", (pedit_id,), one=True)
        if pu and pu["role"] != "admin":
            cks = _perm_selects(parse_perms(pu["perms"]))
            pbox = (f"<details class='addbox' open><summary>🔐 权限设置：{_e(pu['username'])}"
                    f"<span class='tag'>{perm_cn(pu['perms']) or '无页面权限'}</span></summary>"
                    f"<form method='post' action='/users/perms'>"
                    f"<input type='hidden' name='id' value='{pu['id']}'>"
                    f"{cks}"
                    f"<button type='submit' style='margin-left:10px'>保存权限</button>"
                    f"<a class='btn-sm' style='margin-left:8px' href='/users'>取消</a>"
                    f"</form></details>")
    body = (f"<h2>账号管理</h2>{addbox}{pbox}"
            + _dd_bind_box()
            + f"<div class='hintbox'><b>权限说明（逐模块三态）</b>："
            f"<b>无权限</b> = 该页面不显示、直接访问也被拦截；"
            f"<b>只读</b> = 可查看页面与数据，但所有修改按钮隐藏、写接口返回 403；"
            f"<b>可修改</b> = 可查看并执行该页面的全部操作。<br>"
            f"<b>管理员</b>固定拥有全部页面的可修改权限；"
            f"<b>AI 助手</b>同样按这里的设置分权 —— 只读模块只能做查询，"
            f"提出修改/删除会被平台拒绝。</div>"
            f"<table><thead><tr><th>用户名</th><th>显示名</th><th>角色</th><th>页面权限</th><th>状态</th>"
            f"<th>最近登录</th><th>MFA</th><th>钉钉 userId</th><th>操作</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
            f"<div class='hintbox'><b>钉钉 userId 的用途</b>：钉钉审批的<b>任务节点里只有 "
            f"userId、没有姓名</b>，且通讯录接口查不到这些 userId 对应的人。"
            f"在此登记后，「离职账号注销」的节点审批人就可以直接写姓名（如 <b>Peter</b>），"
            f"由平台自动换算成 userId 去精确匹配节点办理人。</div>")
    return page("账号管理", body, "users")


# --------------------------------------------------------------------------
# 用户操作日志（仅管理员可查）
# --------------------------------------------------------------------------
@app.route("/user-log")
@admin_required
def user_log_view():
    """全站用户操作日志：按中文分类记录所有用户行为，保留 6 个月。

    权限：仅 admin 账号可访问（@admin_required + 菜单仅 admin 可见），
          其他账号访问会被 _guard 拦下并重定向回首页。
    """
    # ---- 筛选条件 ----
    cat = (request.args.get("cat") or "").strip()
    who = (request.args.get("who") or "").strip()
    kw = (request.args.get("kw") or "").strip()
    days = max(1, min(365, int(request.args.get("days") or 30)))

    where = ["ts >= NOW() - INTERVAL {0} DAY".format(days)]
    args = []
    if cat:
        where.append("category=%s")
        args.append(cat)
    if who:
        where.append("(username=%s OR display_name=%s)")
        args += [who, who]
    if kw:
        where.append("(summary LIKE %s OR path LIKE %s OR detail LIKE %s)")
        args += ["%" + kw + "%", "%" + kw + "%", "%" + kw + "%"]
    cond = " AND ".join(where)

    # 注意：cond 里的 %s 是给 pymysql 的占位符，不能再用 Python 的 % 去格式化
    # 整个 SQL（会把 %s 当成 Python 占位符吃掉）。这里用字符串拼接。
    total = q("SELECT COUNT(*) c FROM user_op_log WHERE " + cond, tuple(args), one=True)["c"]
    rows = q("SELECT * FROM user_op_log WHERE " + cond +
              " ORDER BY id DESC LIMIT 500", tuple(args))

    # ---- 统计概览 ----
    stat = q("""SELECT category, COUNT(*) c FROM user_op_log
                 WHERE ts >= NOW() - INTERVAL {0} DAY
                 GROUP BY category ORDER BY c DESC""".format(days))
    cats = q("""SELECT DISTINCT category FROM user_op_log
                WHERE ts >= NOW() - INTERVAL {0} DAY ORDER BY category""".format(days))

    # ---- 表格 ----
    trs = []
    for r in rows:
        ok = int(r.get("ok") or 1)
        pill = ("<span class='pill ok'>成功</span>" if ok
                else "<span class='pill bad'>失败</span>")
        meth = ("<span class='pill unk'>%s</span>" % (r.get("method") or ""))
        trs.append(
            "<tr><td class='mono' style='font-size:11px'>%s</td>"
            "<td><b>%s</b><div class='muted' style='font-size:11px'>%s</div></td>"
            "<td>%s</td><td>%s</td><td>%s</td>"
            "<td class='mono' style='font-size:11px'>%s</td>"
            "<td>%s</td><td>%s</td>"
            "<td class='muted' style='font-size:11px'>%s</td></tr>" % (
                _e(str(r.get("ts") or "")[:19]),
                _e(r.get("display_name") or r.get("username") or "-"),
                _e(r.get("username") or ""),
                _e(OP_CATEGORY_CN.get(r.get("category"), r.get("category") or "-")),
                _e(r.get("action") or "-"),
                meth,
                _e((r.get("path") or "")[:60]),
                pill,
                _e(r.get("ip") or "-"),
                _e((r.get("detail") or "")[:70]),
            ))

    # ---- 分类快捷统计卡 ----
    stat_cards = "".join(
        "<div class='card' style='padding:10px 12px'>"
        "<div class='sub'>%s</div><div class='big' style='font-size:20px'>%d</div></div>"
        % (_e(OP_CATEGORY_CN.get(s["category"], s["category"])), int(s["c"]))
        for s in stat)

    # ---- 筛选表单 ----
    cat_opts = "".join(
        "<option value='%s'%s>%s</option>" % (
            _e(c["category"]),
            " selected" if cat == c["category"] else "",
            _e(OP_CATEGORY_CN.get(c["category"], c["category"])))
        for c in cats)
    days_opts = "".join(
        "<option value='%d'%s>%d 天</option>" % (d, " selected" if days == d else "", d)
        for d in (7, 30, 90, 180, 365))

    body = ("<h2>用户操作日志</h2>"
            "<p class='muted'>记录平台内所有账号的操作行为（中文分类），"
            "数据保留 <b>6 个月</b>。本页面仅管理员可查看。</p>"
            "<div class='cards'>%s</div>"
            "<div class='card'><form method='get' class='cfg' style='display:flex;"
            "gap:10px;flex-wrap:wrap;align-items:flex-end'>"
            "<label>时间范围<select name='days'>%s</select></label>"
            "<label>行为分类<select name='cat'><option value=''>全部分类</option>%s</select></label>"
            "<label>操作账号<input name='who' value='%s' placeholder='用户名/显示名'></label>"
            "<label>关键字<input name='kw' value='%s' placeholder='动作/路径/参数'></label>"
            "<button class='btn' type='submit'>筛选</button>"
            "<a class='btn-sm' href='/user-log'>重置</a>"
            "</form></div>"
            "<div class='card'><div class='sub'>共 %d 条（最多显示最近 500 条）</div>"
            "<table><thead><tr><th>时间</th><th>操作人</th><th>分类</th><th>动作</th>"
            "<th>方法</th><th>请求路径</th><th>结果</th><th>来源 IP</th><th>参数</th></tr></thead>"
            "<tbody>%s</tbody></table></div>" % (
                stat_cards, days_opts, cat_opts, _e(who), _e(kw), total,
                "".join(trs) or "<tr><td colspan='9' class='muted'>暂无记录</td></tr>"))
    return page("用户操作日志", body, "userlog")


def _valid_username(u):
    """用户名合法性。

    允许 3-60 位字母、数字、下划线、点、中划线；**也允许纯中文名**（如"冬雨"），
    因为平台账号常直接用钉钉昵称，便于扫码登录时按昵称自动绑定。
    中文名不允许含空格 / 标点 / 路径字符，避免影响 URL 与文件名。
    """
    s = (u or "").strip()
    if not (3 <= len(s) <= 60):
        return False
    if re.match(r"^[A-Za-z0-9_.\-]{3,60}$", s):
        return True
    # 纯中文（或中文+少量安全字符）也放行
    return bool(re.match(r"^[\u4e00-\u9fa5][\u4e00-\u9fa5A-Za-z0-9_.\-]{2,59}$", s))


@app.route("/users/add", methods=["POST"])
@admin_required
def users_add():
    f = request.form
    uname = (f.get("username") or "").strip()
    pw = f.get("password") or ""
    role = f.get("role") if f.get("role") in ("admin", "viewer") else "viewer"
    if not _valid_username(uname):
        flash("用户名需为 3-60 位字母、数字、下划线、点或中划线（也可用纯中文昵称）", "error")
        return redirect(url_for("users_view"))
    if len(pw) < 6:
        flash("密码至少 6 位", "error")
        return redirect(url_for("users_view"))
    perms = _collect_perms(request.form)
    if role == "admin":
        perms = "all"
    try:
        ex("""INSERT INTO mon_user (username, password_hash, display_name, role, perms)
              VALUES (%s,%s,%s,%s,%s)""",
           (uname, generate_password_hash(pw), (f.get("display_name") or "").strip(),
            role, perms))
        flash(f"账号「{uname}」已创建")
    except pymysql.err.IntegrityError:
        flash(f"用户名「{uname}」已存在", "error")
    return redirect(url_for("users_view"))


@app.route("/users/dd_userid", methods=["POST"])
@admin_required
def users_dd_userid():
    """登记/修改账号的钉钉 userId。

    为什么需要：钉钉审批的**任务节点里只有 userId、没有姓名**（新版 API 不返回
    operator 姓名），而通讯录接口对这些 userId 返回 404（invalidParameter.user.notFound）
    → 无法反查姓名。登记后，OA「模板映射」里的节点审批人就可以直接写姓名（如 Peter）。
    """
    uid = int(request.form.get("id") or 0)
    val = (request.form.get("dingtalk_userid") or "").strip()
    u = q("SELECT username, display_name FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        flash("账号不存在", "error")
        return redirect(url_for("users_view"))
    if val and not val.isdigit():
        flash("钉钉 userId 应为纯数字", "error")
        return redirect(url_for("users_view"))
    ex("UPDATE mon_user SET dingtalk_userid=%s WHERE id=%s", (val[:64], uid))
    who = u["display_name"] or u["username"]
    if val:
        flash("已为账号「%s」登记钉钉 userId %s" % (who, val))
        _audit("dingtalk_userid_set", who, "钉钉 userId=%s" % val, True)
    else:
        flash("已清除账号「%s」的钉钉 userId" % who)
        _audit("dingtalk_userid_set", who, "清除钉钉 userId", True)
    return redirect(url_for("users_view"))


@app.route("/users/perms", methods=["POST"])
@admin_required
def users_perms():
    """更新某账号的可修改页面域（仅对非管理员生效）。"""
    uid = int(request.form.get("id") or 0)
    u = q("SELECT username, role FROM mon_user WHERE id=%s", (uid,), one=True)
    if not u:
        flash("账号不存在", "error")
        return redirect(url_for("users_view"))
    if u["role"] == "admin":
        flash("管理员账号不受权限位限制", "error")
        return redirect(url_for("users_view"))
    perms = _collect_perms(request.form)
    ex("UPDATE mon_user SET perms=%s WHERE id=%s", (perms, uid))
    flash(f"账号「{u['username']}」的页面权限已更新：{perm_cn(perms) or '无页面权限'}")
    return redirect(url_for("users_view"))


@app.route("/users/passwd", methods=["POST"])
@admin_required
def users_passwd():
    uid = int(request.form.get("id") or 0)
    pw = request.form.get("password") or ""
    if uid and len(pw) >= 6:
        u = q("SELECT username FROM mon_user WHERE id=%s", (uid,), one=True)
        ex("UPDATE mon_user SET password_hash=%s WHERE id=%s", (generate_password_hash(pw), uid))
        if u:
            # 若改的正是日报页脚里的只读账号，顺手同步密码
            sync_daily_footer(u["username"], pw)
        flash("密码已重置")
    else:
        flash("密码至少 6 位", "error")
    return redirect(url_for("users_view"))


@app.route("/users/toggle", methods=["POST"])
@admin_required
def users_toggle():
    uid = int(request.form.get("id") or 0)
    me = current_user() and uid == current_user()["id"]
    if uid and not me:
        u = q("SELECT role, enabled FROM mon_user WHERE id=%s", (uid,), one=True)
        # 不允许停用最后一个启用的管理员
        if u and u["role"] == "admin" and u["enabled"]:
            n = q("SELECT COUNT(*) c FROM mon_user WHERE role='admin' AND enabled=1", one=True)
            if n["c"] <= 1:
                flash("不能停用唯一的管理员账号", "error")
                return redirect(url_for("users_view"))
        ex("UPDATE mon_user SET enabled = 1 - enabled WHERE id=%s", (uid,))
        flash("账号状态已切换")
    else:
        flash("不能停用当前登录的账号", "error")
    return redirect(url_for("users_view"))


@app.route("/users/delete", methods=["POST"])
@admin_required
def users_delete():
    uid = int(request.form.get("id") or 0)
    me = current_user() and uid == current_user()["id"]
    if not uid or me:
        flash("不能删除当前登录的账号", "error")
        return redirect(url_for("users_view"))
    u = q("SELECT username, role FROM mon_user WHERE id=%s", (uid,), one=True)
    if u and u["role"] == "admin":
        n = q("SELECT COUNT(*) c FROM mon_user WHERE role='admin'", one=True)
        if n["c"] <= 1:
            flash("不能删除唯一的管理员账号", "error")
            return redirect(url_for("users_view"))
    if u:
        ex("DELETE FROM mon_user WHERE id=%s", (uid,))
        flash(f"账号「{u['username']}」已删除")
    return redirect(url_for("users_view"))


@app.route("/password", methods=["POST"])
@login_required
def password_self():
    """登录用户修改自己的密码。"""
    u = current_user()
    old, new = request.form.get("old") or "", request.form.get("new") or ""
    row = q("SELECT password_hash FROM mon_user WHERE id=%s", (u["id"],), one=True)
    if len(new) < 6:
        flash("新密码至少 6 位", "error")
    elif not check_password_hash(row["password_hash"], old):
        flash("原密码不正确", "error")
    else:
        ex("UPDATE mon_user SET password_hash=%s WHERE id=%s", (generate_password_hash(new), u["id"]))
        flash("密码已修改")
    return redirect(request.referrer or url_for("home"))


# --------------------------------------------------------------------------
# ==========================================================================
# Nginx 服务器管理（目标主机）/ 交换机 3D 端口与命令行 / AI 助手
# ==========================================================================
def api_login_required(fn):
    """JSON API 的登录校验：/api/* 在 _guard 里是公开前缀，这里补登录。"""
    @wraps(fn)
    def inner(*a, **kw):
        if current_user() is None:
            return jsonify({"ok": False, "message": "未登录或会话过期"}), 401
        return fn(*a, **kw)
    return inner


def _audit(kind, target, detail, ok=True):
    """高危操作审计（交换机命令行 / Nginx 写入 / AI 执行），落 ops_audit。"""
    try:
        u = current_user() or {}
        ex("INSERT INTO ops_audit (username, kind, target, detail, ok) "
           "VALUES (%s,%s,%s,%s,%s)",
           (u.get("username", ""), kind, str(target)[:190],
            str(detail)[:60000], 1 if ok else 0))
    except Exception:
        pass


# ---------------- Nginx 服务器 ----------------
# --------------------------------------------------------------------------
# VPN 管理（H3C SecPath F1000 防火墙 SSL VPN 用户）
# --------------------------------------------------------------------------
_VPN_MOD = None


def _vpn():
    """惰性加载 mon_vpn 模块（避免循环导入）。"""
    global _VPN_MOD
    if _VPN_MOD is None:
        import mon_vpn
        _VPN_MOD = mon_vpn
    return _VPN_MOD


def _vpn_log(op, username, ok, detail, by_user=""):
    try:
        ex("INSERT INTO vpn_op_log (username, op, by_user, ok, detail) "
           "VALUES (%s,%s,%s,%s,%s)",
           (username or "", op, by_user or "", 1 if ok else 0, str(detail)[:60000]))
    except Exception as e:                                    # noqa: BLE001
        print("[vpn_log] %s" % e)


def vpn_sync(force=False):
    """从防火墙拉取 SSL VPN 用户并更新本地快照。

    返回 (ok, detail)
    """
    m = _vpn()
    try:
        rows = m.list_users()
    except Exception as e:                                    # noqa: BLE001
        det = "拉取失败：%s: %s" % (type(e).__name__, str(e)[:300])
        _vpn_log("sync", "", False, det)
        return False, det
    fw_host = m._vpn_cfg().get("host", "")
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM vpn_user")
            n = 0
            for r in rows:
                cur.execute(
                    """INSERT INTO vpn_user (username, description, user_group,
                        services, user_role, access_limit, state, fw_host, synced_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())""",
                    (r.get("username") or "", r.get("desc") or "",
                     r.get("group") or "", r.get("services") or "",
                     r.get("role") or "", int(r.get("access_limit") or 0),
                     r.get("state") or "Active", fw_host))
                n += 1
    finally:
        conn.close()
    det = "已同步 %d 个 SSL VPN 用户（防火墙 %s）" % (n, fw_host)
    _vpn_log("sync", "", True, det)
    return True, det


def _vpn_rows():
    return q("""SELECT username, description, user_group, services, user_role,
                      access_limit, state, synced_at, fw_host
                 FROM vpn_user ORDER BY description, username""")


@app.route("/vpn")
@login_required
def vpn_view():
    """VPN 用户列表页。"""
    if not can_read("vpn"):
        abort(403)
    m = _vpn()
    writable = can_write("vpn")
    kw = (request.args.get("q") or "").strip()
    if request.args.get("sync") == "1" and writable:
        ok, det = vpn_sync(force=True)
        flash(("同步完成：" if ok else "同步失败：") + det, "error" if not ok else "ok")
    rows = _vpn_rows()
    total = len(rows)
    if kw:
        kl = kw.lower()
        rows = [r for r in rows
                if kl in (r.get("username") or "").lower()
                or kl in (r.get("description") or "").lower()
                or kl in (r.get("user_group") or "").lower()]
    # 最近同步时间
    last = q("SELECT MAX(synced_at) t FROM vpn_user", one=True)
    last_sync = (last or {}).get("t")
    iv = int(conf().get("interval_vpn", 360) or 360)

    trs = ""
    for r in rows:
        u = r["username"]
        desc = r.get("description") or ""
        state = r.get("state") or "Active"
        acts = ""
        if writable:
            mod_form = (
                "<details style='display:inline'><summary class='btn-sm'>修改</summary>"
                "<div class='card' style='margin:6px 0;padding:10px;min-width:320px'>"
                "<form method='post' action='/vpn/modify'>"
                "<input type='hidden' name='username' value='%s'>"
                "<table class='kv'><tbody>"
                "<tr><td style='width:100px'>描述</td><td><input name='description' "
                "value='%s' maxlength='60' placeholder='使用人姓名'></td></tr>"
                "<tr><td>新密码</td><td><input name='password' type='password' "
                "autocomplete='new-password' placeholder='留空=不改'></td></tr>"
                "<tr><td>并发上限</td><td><input name='access_limit' type='number' "
                "min='1' max='1024' value='%s'></td></tr>"
                "<tr><td>用户组</td><td><input name='user_group' value='%s' "
                "maxlength='32'></td></tr>"
                "<tr><td>状态</td><td><select name='state'>"
                "<option value='Active'%s>Active</option>"
                "<option value='Block'%s>Block</option></select></td></tr>"
                "</tbody></table>"
                "<p><button class='btn-sm' type='submit'>保存修改</button></p>"
                "</form></div></details>"
                % (_e(u), _e(desc), r.get("access_limit") or 2,
                   _e(r.get("user_group") or ""),
                   " selected" if state.lower() == "active" else "",
                   "" if state.lower() == "active" else " selected"))
            acts = (mod_form + " "
                "<form method='post' action='/vpn/delete' style='display:inline' "
                "onsubmit=\"return confirm('确认删除防火墙 SSL VPN 用户 %s？此操作不可撤销！')\">"
                "<input type='hidden' name='username' value='%s'>"
                "<button class='btn-sm btn-danger' type='submit'>删除</button></form>"
                % (_e(u), _e(u)))
        pill = "<span class='pill ok'>正常</span>" if state.lower() == "active" \
            else "<span class='pill bad'>%s</span>" % _e(state)
        trs += ("<tr><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%s</td><td>%s</td><td>%s</td><td class='act'>%s</td></tr>"
                % (_e(u), _e(desc) or "<span class='muted'>(空)</span>",
                   _e(r.get("user_group") or "-"), _e(r.get("services") or "-"),
                   _e(r.get("user_role") or "-"),
                   r.get("access_limit") or 0, pill, acts))

    add_form = ""
    if writable:
        add_form = """
<h3>➕ 新增 SSL VPN 用户</h3>
<div class='hintbox'>新用户会直接下发到 H3C 防火墙（{fw}）。
可用服务固定为 <b>SSLVPN</b>，用户组默认 <b>{grp}</b>，角色 <b>{role}</b>，最大并发数默认 <b>{al}</b>。
「描述」填<b>使用人姓名</b>（离职注销时按这一列匹配）。</div>
<form method='post' action='/vpn/add'>
  <table class='kv'><tbody>
    <tr><td style='width:130px'>用户名 *</td><td><input name='username' required
        pattern='[A-Za-z0-9][A-Za-z0-9_.\\-@]{{0,54}}' placeholder='如 zhangsan'></td></tr>
    <tr><td>密码 *</td><td><input name='password' type='password' required
        autocomplete='new-password' placeholder='登录 VPN 的密码'></td></tr>
    <tr><td>描述（使用人姓名）</td><td><input name='description' maxlength='60'
        placeholder='如 张三'></td></tr>
    <tr><td>最大并发数</td><td><input name='access_limit' type='number' min='1' max='1024'
        value='{al}'></td></tr>
    <tr><td>用户组</td><td><input name='user_group' value='{grp}' maxlength='32'></td></tr>
    <tr><td>状态</td><td><select name='state'><option value='Active'>Active（启用）</option>
        <option value='Block'>Block（禁用）</option></select></td></tr>
  </tbody></table>
  <p><button class='btn' type='submit'>创建用户</button></p>
</form>""".format(
        fw=_e(conf().get("vpn_firewall", {}).get("host", "198.51.100.1")),
        grp=_e(m._vpn_cfg().get("default_group", "system")),
        role=_e(m._vpn_cfg().get("default_role", "network-operator")),
        al=m._vpn_cfg().get("default_access_limit", 2))

    body = ("<h2>🔐 VPN 用户管理（H3C SecPath F1000 防火墙）</h2>"
            "<div class='hintbox'>数据来自防火墙 <b>%s</b>，每 <b>%d 分钟</b>自动同步一次。"
            "「描述」列是使用人姓名，<b>离职注销动作会按这一列匹配并删除对应的 VPN 权限</b>。"
            "<br>上次同步：%s · 当前显示 %d / 共 %d 个用户</div>"
            # 新增用户表单放在搜索框**上方**（用户要求）；作为参数传入避免 % 冲突
            "%s"
            "<p><form method='get' action='/vpn' style='display:inline'>"
            "<input type='search' name='q' value='%s' placeholder='搜用户名 / 描述 / 用户组'>"
            "<button class='tb' type='submit'>搜索</button></form> "
            "<a class='btn-sm' href='/vpn'>清空</a> "
            "<a class='btn-sm' href='/vpn?sync=1'>🔄 立即同步</a></p>"
            "<table><thead><tr><th style='width:150px'>用户名</th>"
            "<th style='width:170px'>描述（使用人）</th><th style='width:110px'>用户组</th>"
            "<th style='width:90px'>可用服务</th><th style='width:140px'>角色</th>"
            "<th style='width:90px'>并发上限</th><th style='width:80px'>状态</th>"
            "<th style='width:170px'>操作</th></tr></thead><tbody>%s</tbody></table>"
            % (_e(conf().get("vpn_firewall", {}).get("host", "198.51.100.1")), iv,
               _e(str(last_sync)[:19] if last_sync else "从未同步"),
               len(rows), total,
               add_form,
               _e(kw),
               trs or "<tr><td colspan='8' class='muted'>没有匹配的用户</td></tr>"))
    return page("VPN 管理", body, "vpn")


@app.route("/vpn/sync", methods=["POST"])
@login_required
@perm_required("vpn")
def vpn_sync_now():
    """手动立即同步。"""
    ok, det = vpn_sync(force=True)
    _audit("vpn_sync", "firewall", det, ok)
    flash(("同步完成：" if ok else "同步失败：") + det, "error" if not ok else "ok")
    return redirect(url_for("vpn_view"))


@app.route("/vpn/add", methods=["POST"])
@login_required
@perm_required("vpn")
def vpn_add():
    """新增一个 SSL VPN 用户。"""
    m = _vpn()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    desc = (request.form.get("description") or "").strip()
    grp = (request.form.get("user_group") or "").strip()
    state = (request.form.get("state") or "Active").strip()
    try:
        al = int(request.form.get("access_limit") or 0)
    except ValueError:
        al = 0
    u = current_user() or {}
    try:
        ok, det = m.add_user(username, password, desc=desc, access_limit=al or None,
                             group=grp or None, state=state)
    except Exception as e:                                    # noqa: BLE001
        ok, det = False, "%s: %s" % (type(e).__name__, str(e)[:300])
    _vpn_log("add", username, ok, det, u.get("username", ""))
    _audit("vpn_add", username, det, ok)
    if ok:
        vpn_sync(force=True)
        flash("已创建 VPN 用户 %s（描述：%s）" % (username, desc or "-"))
    else:
        flash("创建失败：" + det, "error")
    return redirect(url_for("vpn_view"))


@app.route("/vpn/modify", methods=["POST"])
@login_required
@perm_required("vpn")
def vpn_modify():
    """修改一个 SSL VPN 用户。"""
    m = _vpn()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    desc = request.form.get("description")
    desc = desc.strip() if desc is not None else None
    grp = (request.form.get("user_group") or "").strip() or None
    state = (request.form.get("state") or "").strip() or None
    try:
        al = int(request.form.get("access_limit") or 0)
    except ValueError:
        al = 0
    u = current_user() or {}
    try:
        ok, det = m.modify_user(username, password=password or None, desc=desc,
                                access_limit=al or None, group=grp, state=state)
    except Exception as e:                                    # noqa: BLE001
        ok, det = False, "%s: %s" % (type(e).__name__, str(e)[:300])
    _vpn_log("mod", username, ok, det, u.get("username", ""))
    _audit("vpn_modify", username, det, ok)
    flash(("已修改 VPN 用户 %s" % username) if ok else ("修改失败：" + det),
          "error" if not ok else "ok")
    if ok:
        vpn_sync(force=True)
    return redirect(url_for("vpn_view"))


@app.route("/vpn/delete", methods=["POST"])
@login_required
@perm_required("vpn")
def vpn_delete():
    """删除一个 SSL VPN 用户。"""
    m = _vpn()
    username = (request.form.get("username") or "").strip()
    u = current_user() or {}
    try:
        ok, det = m.delete_user(username)
    except Exception as e:                                    # noqa: BLE001
        ok, det = False, "%s: %s" % (type(e).__name__, str(e)[:300])
    _vpn_log("del", username, ok, det, u.get("username", ""))
    _audit("vpn_delete", username, det, ok)
    flash(("已删除 VPN 用户 %s" % username) if ok else ("删除失败：" + det),
          "error" if not ok else "ok")
    if ok:
        vpn_sync(force=True)
    return redirect(url_for("vpn_view"))


# --------------------------------------------------------------------------
# 运维平台跳转（统一入口 + 免密跳转）
# --------------------------------------------------------------------------
_PORTAL_MOD = None


def _portal():
    """惰性加载 mon_portal 模块。"""
    global _PORTAL_MOD
    if _PORTAL_MOD is None:
        import mon_portal
        _PORTAL_MOD = mon_portal
    return _PORTAL_MOD


def _portal_cards():
    """平台卡片数据。密码**不进 HTML**（改为密文 + 按需复制，仅管理员可复制）。"""
    m = _portal()
    is_admin = (current_user() or {}).get("role") == "admin"
    out = []
    for p in m.platforms():
        if not int(p.get("enabled", 1)):
            continue
        out.append({
            "id": p["id"], "no": p.get("no", ""), "name": p.get("name", ""),
            "account": p.get("account", ""), "role": p.get("role", ""),
            "url": p.get("url", ""), "type": p.get("type", "generic"),
            "login_url": p.get("login_url", ""),
            "note": p.get("note", ""),
            "has_pwd": bool(p.get("password")),
            # 只传布尔量，明文密码绝不出现在页面 HTML 里
            "pwd_copyable": bool(p.get("password")) and is_admin,
            "auto": p.get("type") in ("h3c_web", "pve"),
        })
    return out


@app.route("/portal")
@login_required
def portal_view():
    """运维平台跳转页。"""
    if not can_read("portal"):
        abort(403)
    m = _portal()
    cards = _portal_cards()
    kw = (request.args.get("q") or "").strip().lower()
    if kw:
        cards = [c for c in cards
                 if kw in (c["name"] or "").lower()
                 or kw in (c["account"] or "").lower()
                 or kw in (c["url"] or "").lower()]

    trs = ""
    # 序号按显示顺序自动编号（1..N）：配置里的静态 no 字段曾有重复/空缺，
    # 直接引用会导致两行都显示「1」（2026-11-12 修）。
    for idx, c in enumerate(cards, 1):
        if c["auto"]:
            # target=_blank：在新标签页完成代登录并跳转，itops 原页面保持不动
            btn = ("<form method='post' action='/portal/login' target='_blank' "
                   "style='display:inline'>"
                   "<input type='hidden' name='pid' value='%s'>"
                   "<button class='btn-sm' type='submit'>🔑 一键免密登录</button></form> "
                   % _e(c["id"]))
        else:
            # 不做自动登录：新标签打开该平台的密码登录页，用户自行输入账号密码
            lu = c["login_url"] or c["url"]
            btn = ("<a class='btn-sm' href='%s' target='_blank' rel='noopener noreferrer'>"
                   "🔑 打开登录页</a>" % _e(lu))
        pwd = ("<span class='pill ok'>已配置</span>" if c["has_pwd"]
               else "<span class='pill unk'>未配置</span>")
        if c["pwd_copyable"]:
            # 只显示密文；点「复制」时才通过接口取真实密码写入剪贴板
            pwd += ("<div class='muted' style='font-size:11px;margin-top:3px'>"
                    "密码 <code>********</code> "
                    "<button class='btn-sm' type='button' "
                    "onclick=\"copyPortalPwd('%s',this)\">复制</button></div>"
                    % _e(c["id"]))
        note = ("<div class='muted' style='font-size:11px'>%s</div>" % _e(c["note"])) if c["note"] else ""
        trs += (
            "<tr><td class='mono'>%s</td><td><b>%s</b>%s</td>"
            "<td class='mono'>%s</td><td>%s</td><td>%s</td>"
            "<td class='mono' style='font-size:11px'>%s</td>"
            "<td>%s</td><td class='act'>%s</td></tr>"
            % (_e(str(idx)), _e(c["name"]), note,
               _e(c["account"]), _e(c["role"]), pwd,
               _e(c["url"]), btn, ""))

    body = ("<h2>🔗 运维平台跳转</h2>"
            "<div class='hintbox'>统一入口：所有跳转都在<b>新标签页</b>打开，ITOps 页面保持不动。"
            "点「🔑 一键免密登录」由平台代填账号密码；点「🔑 打开登录页」则跳到对方密码登录页自行输入。"
            "密码一律以密文显示，管理员可点「复制」取用（页面源码不含明文）。<br>"
            "当前共 %d 个平台%s。</div>"
            "<p><form method='get' action='/portal' style='display:inline'>"
            "<input type='search' name='q' value='%s' placeholder='搜平台名 / 账号 / 地址'>"
            "<button class='tb' type='submit'>搜索</button></form> "
            "<a class='btn-sm' href='/portal'>清空</a></p>"
            "<table><thead><tr><th style='width:44px'>NO.</th>"
            "<th style='width:170px'>平台名称</th><th style='width:190px'>账户</th>"
            "<th style='width:90px'>角色</th><th style='width:80px'>凭据</th>"
            "<th style='width:230px'>访问链接</th><th style='width:130px'>操作</th></tr>"
            "</thead><tbody>%s</tbody></table>"
            "<script>\n"
            "function copyPortalPwd(pid, btn){\n"
            "  var old = btn.textContent;\n"
            "  btn.disabled = true; btn.textContent = '读取中…';\n"
            "  fetch('/portal/pwd/' + encodeURIComponent(pid), {credentials:'same-origin'})\n"
            "    .then(function(r){ return r.json(); })\n"
            "    .then(function(j){\n"
            "      if(!j.ok){ throw new Error(j.message || '无权限'); }\n"
            "      if(navigator.clipboard && window.isSecureContext){\n"
            "        return navigator.clipboard.writeText(j.password);\n"
            "      }\n"
            "      var ta=document.createElement('textarea');\n"
            "      ta.value=j.password; ta.style.position='fixed'; ta.style.opacity='0';\n"
            "      document.body.appendChild(ta); ta.select();\n"
            "      document.execCommand('copy'); document.body.removeChild(ta);\n"
            "    })\n"
            "    .then(function(){ btn.textContent='已复制 ✓'; })\n"
            "    .catch(function(e){ btn.textContent='失败：'+e.message; })\n"
            "    .finally(function(){ setTimeout(function(){ btn.disabled=false; btn.textContent=old; }, 1800); });\n"
            "}\n"
            "</script>"
            % (len(cards),
               "（筛选后 %d 个）" % len(cards) if kw else "",
               _e(request.args.get("q") or ""),
               trs or "<tr><td colspan='7' class='muted'>没有匹配的平台</td></tr>"))
    return page("平台跳转", body, "portal")


def _portal_redirect_page(url: str, name: str, err: str = "") -> str:
    """免密登录后的中转页（在**新标签页**里打开）。

    关键点：`<meta name="referrer" content="no-referrer">` 让浏览器跳转时
    **不带 Referer**。实测 H3C 防火墙 /wnm/frame/redirect.php 对跨域 Referer
    （itops.example.com）直接返回 HTTP 400，不带 Referer 才返回 200。
    用 location.replace 而不是 302，是因为 302 由 itops 域发起，浏览器必定带
    itops 的 Referer，无法靠服务端去掉。
    """
    if err:
        return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<meta name='referrer' content='no-referrer'><title>跳转失败</title>"
                "</head><body style='font:14px/1.6 sans-serif;padding:32px'>"
                "<h3>自动登录失败</h3><p>%s</p>"
                "<p><a href='javascript:window.close()'>关闭本页</a>，"
                "回到 ITOps 页点「打开登录页」手动登录。</p></body></html>" % _e(err))
    # json.dumps 保证 URL 里的引号/反斜杠不会破坏 JS 字符串
    import json as _json
    js_url = _json.dumps(url, ensure_ascii=False)
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='referrer' content='no-referrer'>"
            "<title>正在打开 %s…</title></head>"
            "<body style='font:14px/1.6 sans-serif;padding:32px'>"
            "<p>正在打开 <b>%s</b> 的新标签页… 如未自动跳转，"
            "<a href='%s' rel='noreferrer'>点这里</a>。</p>"
            "<script>location.replace(%s);</script></body></html>"
            % (_e(name), _e(name), _e(url), js_url))


@app.route("/portal/pwd/<pid>")
@login_required
def portal_pwd(pid):
    """按需返回平台密码（仅管理员）。页面 HTML 本身不含明文。"""
    if not is_admin() or not can_read("portal"):
        return jsonify({"ok": False, "message": "仅管理员可复制平台密码"})
    m = _portal()
    p = m.platform_by_id(pid)
    if not p:
        return jsonify({"ok": False, "message": "平台不存在"})
    _audit("portal_pwd_copy", p.get("name") or pid, "管理员复制平台密码", True)
    return jsonify({"ok": True, "password": p.get("password") or ""})


@app.route("/portal/login", methods=["POST"])
@login_required
@perm_required("portal")
def portal_login():
    """代登录 + 跳转到**新标签页**（ITOps 原页面不动）。"""
    m = _portal()
    pid = (request.form.get("pid") or "").strip()
    p = m.platform_by_id(pid)
    name = (p or {}).get("name") or pid
    if not p:
        return _portal_redirect_page("", "", "未找到平台：%s" % _e(pid))

    ok, det, url = m.auto_login(p)
    _audit("portal_login", name, det, ok)
    if not ok:
        return _portal_redirect_page(
            "", name, "%s（可回 ITOps 页点「🔑 打开登录页」手动登录）" % det)
    # H3C：sessionid 在 URL 里 → 中转页不带 Referer 跳转（修复防火墙 400）
    if isinstance(url, str):
        return _portal_redirect_page(url, name)
    # PVE：必须同源带 Cookie → 走平台反代
    if isinstance(url, dict):
        return _portal_redirect_page("/portal/pve/%s/" % pid, name)
    return _portal_redirect_page("", name, "平台未返回跳转地址")



@app.route("/portal/pve/<pid>/", defaults={"sub": ""},
           methods=["GET", "POST", "PUT", "DELETE"])
@app.route("/portal/pve/<pid>/<path:sub>", methods=["GET", "POST", "PUT", "DELETE"])
@login_required
@perm_required("portal")
def portal_pve_proxy(pid, sub):
    """PVE 反向代理（注入登录 Cookie，实现同源免密访问）。"""
    m = _portal()
    body = request.get_data() or None
    # CSRFPreventionToken：PVE 前端写操作必须带（前端从页面里读后放入请求头）
    fwd = {k: v for k, v in request.headers
           if k.lower() in ("content-type", "accept", "csrfpreventiontoken")}
    # 优先复用浏览器持有的 PVEAuthCookie（代理已下发），避免每次请求都重新换 ticket
    extra_cookie = ""
    bcookie = request.cookies.get("PVEAuthCookie")
    if bcookie:
        extra_cookie = "PVEAuthCookie=" + bcookie
    st, ctype, data, extra = m.pve_proxy(pid, "/" + sub,
                                          method=request.method, body=body,
                                          headers=fwd, extra_cookie=extra_cookie)
    resp = Response(data, status=st)
    resp.headers["Content-Type"] = ctype or "application/octet-stream"
    for k, v in extra:
        resp.headers.add(k, v)
    # 前端是 ExtJS，绝对路径需重写为代理前缀。
    # ⚠ 只重写已知安全模式（api2/pve2/pwt/novnc/控制台端点），不能盲目把 `"/` 全替换 ——
    #   JS 里有 `=== '/'` 之类的路径比较逻辑，盲目替换会破坏前端功能。
    #   PVE 9.2 index 引用清单：/pve2/... /pwt/... /qrcode.min.js /proxmoxlib.js
    #   ⚠ PVE 9 返回 JS 的 MIME 是 application/javascript（不是 text/javascript），
    #     条件漏了它会导致 JS 不重写、浏览器直连 /api2/... 404（2026-11-12 修）
    ct_l = (ctype or "").lower()
    if (ct_l.startswith("text/html") or ct_l.startswith("text/javascript")
            or ct_l.startswith("application/javascript")):
        txt = data.decode("utf-8", "replace")
        base = "/portal/pve/%s" % pid
        for pat in ("/api2/", "/pve2/", "/pwt/", "/novnc/", "/vncwebsocket/",
                    "/termproxy/", "/qrcode.min.js", "/proxmoxlib.js"):
            for q in ('"', "'"):
                txt = txt.replace(q + pat, q + base + pat)
        # HTML 里的 href="/"（logo 回首页）单独处理
        if ctype.startswith("text/html"):
            txt = txt.replace('href="/"', 'href="%s/"' % base)
        resp = Response(txt, status=st)
        resp.headers["Content-Type"] = ctype or "text/html; charset=utf-8"
        # index/JS 不缓存：PVE 版本升级后引用会变，缓存旧 HTML 会加载失效的旧资源
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/portal/probe/<pid>")
@login_required
@perm_required("portal")
def portal_probe(pid):
    """探测平台可达性（AJAX 用）。"""
    m = _portal()
    p = m.platform_by_id(pid)
    if not p:
        return jsonify({"ok": False, "msg": "未找到平台"}), 404
    ok, det = m.probe(p)
    return jsonify({"ok": ok, "msg": det})


@app.route("/nginx")
@login_required
def nginx_view():
    if not can_read("nginx"):
        flash("该页面需要 Nginx 管理权限（只读或可修改）")
        return redirect(url_for("home"))
    if not mon_nginx.enabled():
        return page("Nginx", "<h2>Nginx 管理</h2><div class='card muted'>"
                    "未配置 nginx 服务器（conf/config.json → nginx 段）</div>", "nginx")
    err, files = "", []
    try:
        files = mon_nginx.list_confs()
    except Exception as e:
        err = str(e)
    # ---- 配置内容检索（FTS5 索引）----
    # 复用本页刚列出来的文件清单（避免为建索引再连一次远端）；
    # 索引只把「新增/变更」的文件拉回来，常态下页面刷新几乎没有远端 IO。
    q = (request.args.get("q") or "").strip()
    qre = request.args.get("re") == "1"
    qdir = (request.args.get("dir") or "").strip()
    hlno = (request.args.get("hl") or "").strip()
    idx = {"files": 0, "lines": 0, "indexed_lines": 0, "bytes": 0, "indexed_at": "",
           "changed": 0, "ms": 0, "skipped": False}
    sres = {"results": [], "files": 0, "total": 0, "ms": 0, "error": "", "mode": ""}
    idx_err = ""
    if files:
        try:
            idx = mon_nginx.sync_index(force=(request.args.get("rebuild") == "1"),
                                       lister=lambda: files)
            if q:
                sres = mon_nginx.search(q, limit=40, per_file=4, dir_prefix=qdir,
                                        regex=qre)
        except Exception as e:
            idx_err = str(e)
    fpath = (request.args.get("f") or "").strip()
    content, ferr, backups = "", "", []
    if fpath:
        try:
            content = mon_nginx.read_conf(fpath)
            backups = mon_nginx.backups_of(fpath)
        except Exception as e:
            ferr = str(e)
    writable = can_write("nginx")
    # ---- 编辑器：内联在该文件所在行下方展开（备份文件等不在清单里则兜底到表格下）----
    editor = ""
    if fpath:
        if ferr:
            editor = f"<div class='flash err'>读取失败：{_e(ferr)}</div>"
        else:
            ro = "" if writable else "readonly"
            note = "" if writable else \
                "<div class='muted'>只读展示（需要 Nginx 修改权限才能保存）</div>"
            bakl = " · ".join(
                f"<a class='plain' href='/nginx?f={_e(b)}'>{_e(b.split('/')[-1])}</a>"
                for b in backups[:6]) or "-"
            savebtn = ('<button class="tb" type="submit">💾 保存并校验</button>'
                       if writable else '')
            tip = ('保存后自动 nginx -t 校验 → 失败自动还原 → 通过即 reload 生效。'
                   if writable else '（只读展示）')
            hlbox = ""
            if hlno.isdigit() and int(hlno) > 0:
                ln = int(hlno)
                try:
                    ctx = mon_nginx.file_context(fpath, ln, 6, 6)
                except Exception:
                    ctx = []
                if ctx:
                    rows_hl = "".join(
                        "<div class='hitline%s'><span class='hitline-no'>%s</span>  %s</div>"
                        % ("' style='background:rgba(43,245,182,.10)" if c["lineno"] == ln else "",
                           c["lineno"], _e(c["text"]))
                        for c in ctx)
                    hlbox = ("<div class='hintbox'>📍 命中位置 <b>L%s</b>"
                             "（编辑框已滚到该行）：%s</div>" % (ln, rows_hl))
            editor = (
                "<div class='edbox'>"
                f"<div class='edhd'>📝 <b>{_e(fpath)}</b>"
                "<a class='btn-sm edclose' href='/nginx'>收起 ✕</a></div>"
                f"{note}"
                "<form method='post' action='/nginx/save' "
                "onsubmit=\"return confirm('保存将覆盖远端配置\\n（自动 nginx -t 校验，失败自动还原）\\n确认保存？')\">"
                f"<input type='hidden' name='path' value='{_e(fpath)}'>"
                f"<textarea class='confed' name='content' {ro} spellcheck='false'>{_e(content)}</textarea>"
                f"{hlbox}"
                f"<div class='confmeta'>{tip} 历史备份：{bakl}</div>"
                f"{savebtn}"
                "</form></div>")
    # ---- 文件清单（按目录分组）；正在编辑的文件在它自己那行下面展开编辑框 ----
    groups = {}
    for f in files:
        groups.setdefault(f["dir"], []).append(f)
    rows, fpath_in_list = [], False
    for d in sorted(groups):
        rows.append(f"<tr><td colspan=4 class='muted' style='font-weight:600'>{_e(d)}/</td></tr>")
        for f in groups[d]:
            active = bool(fpath) and f["path"] == fpath
            if active:
                fpath_in_list = True
            cls = " class='editing'" if active else ""
            rows.append(
                f"<tr{cls}><td><a href='/nginx?f={_e(f['path'])}'>{_e(f['name'])}</a></td>"
                f"<td class='muted'>{f['size']} B</td><td class='muted'>{f['mtime']}</td>"
                f"<td><a class='btn-sm' href='/nginx?f={_e(f['path'])}'>查看/编辑</a></td></tr>")
            if active:
                rows.append("<tr class='editrow' id='editrow'><td colspan='4'>"
                            + editor + "</td></tr>")
    fallback = ("<h2>编辑：%s</h2>%s" % (_e(fpath), editor)) if (fpath and not fpath_in_list) else ""
    scroll_js = ("<script>var _e0=document.getElementById('editrow');"
                 "if(_e0){_e0.scrollIntoView({block:'center'});}"
                 "var _ta=document.querySelector('.confed'),_ln=%s;"
                 "if(_ta&&_ln>0){var _lh=parseFloat(getComputedStyle(_ta).lineHeight)||18;"
                 "_ta.scrollTop=Math.max(0,(_ln-1)*_lh-_ta.clientHeight/2);}</script>"
                 ) % (int(hlno) if hlno.isdigit() else 0) if fpath_in_list else ""
    opbar = ""
    if writable:
        opbar = ("<div class='opbar'>"
                 "<button class='tb ghost' type='button' onclick=\"return ngOp('test')\">"
                 "🧪 语法校验（nginx -t）</button>"
                 "<button class='tb' type='button' onclick=\"return ngOp('reload')\">"
                 "🔄 重载配置 reload</button>"
                 "<button class='tb warn' type='button' onclick=\"return ngOp('restart')\">"
                 "♻️ 重启 Nginx</button>"
                 "<span class='muted'>重载 = 平滑生效不中断；重启 = 停止后重新启动（约 1~3 秒中断）</span>"
                 "</div>"
                 "<pre class='term' id='ngout' style='display:none'></pre>"
                 "<script>" + NGINX_OP_JS + "</script>")
    logs_box = ""
    if writable:
        try:
            st_raw = mon_nginx.service_status()["raw"]
        except Exception as e:
            st_raw = "获取失败：%s" % e
        try:
            elog = mon_nginx.tail_log("error", 25)
        except Exception as e:
            elog = "获取失败：%s" % e
        logs_box = ("<h2>运行状态与日志</h2> "
                    "<div class='grid2'>"
                    f"<div><div class='sub'>服务状态（nginx -v / 进程 / 监听端口）</div><pre class='term'>{_e(st_raw)}</pre></div>"
                    f"<div><div class='sub'>error.log 尾部</div><pre class='term'>{_e(elog)}</pre></div>"
                    "</div>")
    def _mk(sn):
        """把索引片段里的 << >> 标记转成 <mark>（先分段再转义，避免误伤原文的 <<）。"""
        out, first = [], True
        for chunk in (sn or "").split("<<"):
            if first:
                out.append(_e(chunk))
                first = False
                continue
            a, _, b = chunk.partition(">>")
            out.append("<mark>" + _e(a) + "</mark>" + _e(b))
        return "".join(out)

    dir_opts = "".join(
        "<option value='%s'%s>%s</option>" % (_e(d), " selected" if d == qdir else "", _e(d))
        for d in sorted(set(f["dir"] for f in files)))
    _ng_iv = int(conf().get("interval_nginx", 360) or 360)
    if idx.get("skipped"):
        idx_txt = "索引已是最新（%d ms，未连远端）" % idx.get("ms", 0)
    else:
        idx_txt = "本次同步 %d 个变更文件 / %d 个文件（%d ms）" % (
            idx.get("changed", 0), idx.get("files", 0), idx.get("ms", 0))
    search_box = (
        "<h2>🔍 配置内容检索</h2>"
        "<form class='ngsearch' method='get' action='/nginx'>"
        "<input type='search' name='q' value='%s' placeholder='搜配置内容：server_name、proxy_pass、198.51.100.97.50.133 …（空格=都要有，-词=排除，「短语」）'>"
        "<select name='dir'><option value=''>全部目录</option>%s</select>"
        "<label class='muted'><input type='checkbox' name='re' value='1'%s> 正则</label>"
        "<button class='tb' type='submit'>搜索</button>"
        "<a class='btn-sm' href='/nginx?rebuild=1' title='重新拉取所有配置的内容建索引'>♻️ 重建索引</a>"
        "%s</form>"
        "<div class='ngindex'>索引：%d 个文件 / %d 行 / %.1f KB · 上次索引 %s · %s"
        " · 每 %s 分钟自动同步%s</div>") % (
        _e(q), dir_opts, " checked" if qre else "", "",
        idx.get("files", 0), idx.get("indexed_lines", 0),
        idx.get("bytes", 0) / 1024.0, _e(idx.get("indexed_at") or "-"), idx_txt,
        _ng_iv,
        ("　·　<b style='color:#ffb648'>索引不可用：%s</b>" % _e(idx_err)) if idx_err else "")
    if q:
        if sres.get("error"):
            search_box += "<div class='flash err'>%s</div>" % _e(sres["error"])
        elif not sres["results"]:
            search_box += ("<div class='card muted'>没有匹配「%s」的内容"
                           "（%d ms）%s</div>") % (
                _e(q), sres.get("ms", 0),
                "，可试试去掉一些词或改用正则" if sres.get("mode") == "fts" else "")
        else:
            srows = []
            for f in sres["results"]:
                link = "/nginx?f=%s" % urllib.parse.quote(f["path"])
                srows.append(
                    "<tr><td colspan=3 class='hitfile'>📄 <a href='%s'>%s</a>"
                    "<span class='muted'>（命中 %d 处，最多显示 %d 处）</span></td></tr>"
                    % (link, _e(f["path"]), f["total"], len(f["hits"])))
                for h in f["hits"]:
                    ln = int(h["lineno"] or 0)
                    tag = "文件名" if ln == 0 else "L%d" % ln
                    href = ("%s&hl=%d" % (link, ln)) if ln else link
                    srows.append(
                        "<tr><td class='hitline-no'><a href='%s'>%s</a></td>"
                        "<td colspan=2><span class='hitline'>%s</span></td></tr>"
                        % (href, tag, _mk(h["snippet"])))
            search_box += (
                "<div class='card muted'>命中 <b>%d</b> 个文件 / 约 <b>%d</b> 处，"
                "用时 %d ms（点行号可直接跳到该文件那一行）</div>"
                "<table class='filelist'><thead><tr><th style='width:70px'>行</th>"
                "<th colspan=2>内容片段</th></tr></thead><tbody>%s</tbody></table>"
                % (sres["files"], sres["total"], sres.get("ms", 0), "".join(srows)))
    body = (f"<h2>Nginx 服务器 {mon_nginx.server_label()}</h2>"
            + (f"<div class='flash err'>{_e(err)}</div>" if err else "")
            + ("<div class='hintbox'>✏️ 点某行「查看/编辑」，编辑框会在<b>该文件下方就地展开</b>。"
               "业内通用写流程：编辑 conf → 保存 → 自动 <b>nginx -t</b> 校验 → "
               "失败自动还原原文件 → 通过后 reload 生效；每次保存留 .bak-时间戳 备份。"
               "需要 <b>Nginx 管理</b> 修改权限。</div>")
            + opbar
            + search_box
            + f"<h2>站点配置文件（{len(files)} 个）</h2>"
            + "<table class='filelist'><thead><tr><th>文件</th><th>大小</th><th>最后修改</th><th></th></tr></thead>"
              f"<tbody>{''.join(rows) or '<tr><td colspan=4 class=muted>无文件</td></tr>'}</tbody></table>"
            + fallback + logs_box + scroll_js)
    return page("Nginx", body, "nginx")


@app.route("/nginx/save", methods=["POST"])
@login_required
def nginx_save():
    if not can_write("nginx"):
        abort(403)
    path = request.form.get("path", "")
    content = request.form.get("content", "")
    try:
        r = mon_nginx.write_conf(path, content, do_reload=True)
    except Exception as e:
        r = {"ok": False, "message": str(e)}
    _audit("nginx_write", path, r.get("message", ""), r.get("ok"))
    cache_bump("nginx")
    try:
        mon_nginx._safe_path(path)      # 转发前校验，防注入脚本串
        dest = path
    except Exception:
        dest = ""
    msg = json.dumps(r.get("message") or ("已保存" if r.get("ok") else "失败"),
                     ensure_ascii=False)
    return ("<script>alert(%s);location='/nginx?f=%s'</script>"
            % (msg, urllib.parse.quote(dest, safe="")))


# ---------------- 交换机 3D 端口面板 + 命令行 ----------------
@app.route("/nginx/op", methods=["POST"])
@login_required
def nginx_op():
    """Nginx 服务操作：语法校验 / 重载 / 重启（需要 Nginx 修改权限）。"""
    if not can_write("nginx"):
        abort(403)
    j = request.get_json(silent=True) or {}
    op = (j.get("op") or request.form.get("op") or "").strip()
    if op == "test":
        ok, msg = mon_nginx.test_config()
        msg = "nginx -t 语法校验：\n" + msg
    elif op == "reload":
        ok, msg = mon_nginx.reload_service()
    elif op == "restart":
        ok, msg = mon_nginx.restart_service()
    else:
        return jsonify({"ok": False, "message": "未知操作：%s" % op}), 400
    _audit("nginx_" + op, str(mon_nginx.CFG.get("host", "")), msg[:4000], ok)
    cache_bump("nginx")
    return jsonify({"ok": ok, "message": msg})


@app.route("/switch/<int:did>")
@login_required
def switch_view(did):
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    d = q("SELECT * FROM device WHERE id=%s AND domain='switch'", (did,), one=True)
    if not d:
        abort(404)
    ip = (d.get("host") or d.get("code") or "").strip()
    creds = mon_cli.device_creds(ip)
    cli_ok = bool(creds) and (creds.get("login") or "ssh").lower() == "ssh"
    cfg_ok = can_write("switch")
    cfg_note = "" if cfg_ok else \
        "<div class='muted'>命令行仅可执行只读命令；配置命令需要「交换机」修改权限。</div>"
    cli_disabled = "" if cli_ok else \
        "<div class='flash err'>该设备不在凭据表（devices.json）或是 telnet 登录，网页命令行不可用。</div>"
    cfg_btn = ('<button class="tb" onclick="cliRun(\'config\')">⚙ 执行（配置模式）</button>'
               if cfg_ok else "")
    pre = mon_traffic.read_ports(ip)
    pj = json.dumps({"ports": pre.get("ports") or [], "scanned_at": pre.get("scanned_at") or ""},
                    ensure_ascii=True).replace("</", "<\\/")
    body = f"""
    <h2>🔀 {_e(d['name'])} <span class="muted mono">{_e(ip)}</span>
      <a class="btn-sm" href="/device/{did}">← 设备详情</a></h2>
    <div class="sw3d"><div class="swpanel" id="swpanel">
      <div class="swhead"><span class="swname">{_e(d['name'])}</span>
        <span class="swmeta">{_e(d['role'])} · {_e(d['location'])} · 预存秒开 + 实时核对</span>
        <span class="swled"><span><i style="background:#2bf5b6"></i>up</span>
        <span><i style="background:#3a5780"></i>down</span>
        <span><i style="background:#6b7f9c"></i>管理关闭</span></span></div>
      <div id="swports"><div class="muted">正在加载端口面板…</div></div>
      <div class="muted" id="swportinfo" style="font-size:11.5px;margin-top:6px">拖拽面板可旋转视角 · 悬停端口看详情</div>
      <div style="margin-top:6px"><button class="tb ghost btn-sm" type="button" id="swportreload">🔄 重新读取设备</button>
      <span class="muted" style="font-size:11.5px">预存数据秒开；点此与设备实时核对一次</span></div>
    </div></div>
    <h2>命令行配置</h2>{cfg_note}{cli_disabled}
    <div class="card">
      <div style="margin-bottom:8px">
        <button class="tb" onclick="cliRun('view')">▶ 执行（只读）</button>
        {cfg_btn}
        <button class="tb ghost" onclick="quickCmd('display current-configuration')">读当前配置</button>
        <button class="tb ghost" onclick="quickCmd('display interface brief')">端口摘要</button>
        <button class="tb ghost" onclick="quickCmd('display version')">版本</button>
        <button class="tb ghost" onclick="document.getElementById('cliout').textContent=''">清屏</button>
      </div>
      <textarea id="cmdin" class="cmdin mono" placeholder="每行一条命令，如：&#10;display current-configuration interface GigabitEthernet1/0/1&#10;（配置模式下先 system-view，逐行写配置，最后 quit）"></textarea>
      <div class="muted" style="margin:6px 0">[Y/N] 确认提示自动应答 Y；所有执行（含命令与回显）落审计表 ops_audit。</div>
      <pre id="cliout" class="term">（回显区）</pre>
    </div>
    <script>
    var DID = {did}, ROT = {{x: 12, y: -8}};
    var panel = document.getElementById('swpanel');
    function applyRot(){{ panel.style.transform = 'rotateX(' + ROT.x + 'deg) rotateY(' + ROT.y + 'deg)'; }}
    applyRot();
    (function(){{ var drag=false, sx=0, sy=0, ox=0, oy=0;
      var zone = panel.parentElement;
      zone.addEventListener('mousedown', function(e){{ drag=true; sx=e.clientX; sy=e.clientY; ox=ROT.y; oy=ROT.x; e.preventDefault(); }});
      document.addEventListener('mousemove', function(e){{ if(!drag) return;
        ROT.y = Math.max(-38, Math.min(38, ox + (e.clientX - sx) / 6));
        ROT.x = Math.max(-18, Math.min(32, oy - (e.clientY - sy) / 8)); applyRot(); }});
      document.addEventListener('mouseup', function(){{ drag=false; }});
    }})();
    function esc(s){{ var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }}
    </script>
    <script>window.SW_PORT_DID = {did};</script>
    <script>window.SWPORTS = {pj};</script>
    <script>{SW_PORT_JS}</script>
    <script>
    function quickCmd(c){{ var t = document.getElementById('cmdin'); t.value = c + '\\n'; cliRun('view'); }}
    function cliRun(mode){{
      var cmds = document.getElementById('cmdin').value.split('\\n').filter(function(x){{ return x.trim(); }});
      if (!cmds.length) return;
      var out = document.getElementById('cliout');
      out.textContent = '执行中…';
      fetch('/api/switch/' + DID + '/cli', {{method:'POST', headers:{{'Content-Type':'application/json'}},
        body: JSON.stringify({{commands: cmds, mode: mode}})}}).then(function(r){{ return r.json(); }})
        .then(function(d){{ out.textContent = d.output || d.message || '(无回显)'; out.scrollTop = out.scrollHeight; }})
        .catch(function(e){{ out.textContent = '请求失败: ' + e; }});
    }}
    </script>"""
    return page(d["name"], body, "switch")


@app.route("/api/switch/<int:did>/ports")
@api_login_required
def api_switch_ports(did):
    if not can_read("switch"):
        return jsonify({"ok": False, "message": "403：需要交换机查看权限"}), 403
    d = q("SELECT host, code, extra_json FROM device WHERE id=%s AND domain='switch'",
          (did,), one=True)
    if not d:
        return jsonify({"ok": False, "message": "设备不存在"}), 404
    ip = (d.get("host") or d.get("code") or "").strip()
    # 「预存模式」：只读数据库，毫秒级返回（前端首屏用）
    if request.args.get("prestore"):
        pre = mon_traffic.read_ports(ip)
        return jsonify({"ok": True, "prestore": True, "ports": pre["ports"],
                        "scanned_at": pre["scanned_at"], "changed": []})
    comm = ""
    try:
        comm = (json.loads(d.get("extra_json") or "{}") or {}).get("community", "")
    except Exception:
        pass
    try:
        live = mon_cli.port_status(ip, comm)
    except Exception as e:
        return jsonify({"ok": False, "message": str(e), "ports": []})
    if not live.get("ok"):
        return jsonify(live)
    # 与预存比对：只更新有差异的端口，把差异明细返回给前端高亮
    ports, changed, stat = mon_traffic.compare_ports(ip, live.get("ports") or [])
    return jsonify({"ok": True, "ports": ports, "ts": live.get("ts"),
                    "changed": changed, "scan_stat": stat,
                    "checked_at": datetime.now().strftime("%H:%M:%S")})


def _cli_err_lines(out: str) -> str:
    """设备回显里的错误行（H3C 以 % 开头），拼成摘要。"""
    errs = [ln.strip() for ln in (out or "").splitlines() if ln.strip().startswith("%")]
    return "；".join(errs)[:280]


def push_fail_notify(title: str, md: str):
    """网页操作失败 → 立即推送钉钉群机器人（不等日报）。推送自身失败静默。"""
    try:
        import mon_alert
        mon_alert.send_markdown(title, md)
    except Exception:
        pass


def notify_switch_fail(ip, dev_name, mode, cmds, err, by=""):
    """交换机操作失败统一推送。mode ∈ view/config。"""
    u = current_user() or {}
    by = by or u.get("display_name") or u.get("username") or "-"
    mode_cn = "配置（写）" if mode == "config" else "查看"
    cmd_txt = " ｜ ".join("`%s`" % c for c in (cmds or [])[:5])
    if len(cmds or []) > 5:
        cmd_txt += " …等 %d 条" % len(cmds)
    md = ["### ⚠️ 交换机网页操作失败", "",
          "- **设备**：%s（%s）" % (ip, dev_name or "-"),
          "- **操作人**：%s" % by,
          "- **模式**：%s" % mode_cn,
          "- **命令**：%s" % (cmd_txt or "-"),
          "- **错误**：%s" % str(err)[:300],
          "- **时间**：%s" % time.strftime("%Y-%m-%d %H:%M:%S")]
    push_fail_notify("交换机网页操作失败", "\n".join(md))


@app.route("/api/switch/<int:did>/cli", methods=["POST"])
@api_login_required
def api_switch_cli(did):
    if not can_read("switch"):
        return jsonify({"ok": False, "output": "403：需要交换机查看权限"}), 403
    d = q("SELECT host, code, name FROM device WHERE id=%s AND domain='switch'", (did,), one=True)
    if not d:
        return jsonify({"ok": False, "message": "设备不存在"}), 404
    ip = (d.get("host") or d.get("code") or "").strip()
    j = request.get_json(silent=True) or {}
    mode = "config" if j.get("mode") == "config" else "view"
    cmds = j.get("commands") or []
    if not isinstance(cmds, list):
        cmds = [cmds]
    cmds = [str(x)[:500] for x in cmds][:60]
    if mode == "config" and not can_write("switch"):
        return jsonify({"ok": False, "output": "403：需要「交换机」修改权限"}), 403
    try:
        out = mon_cli.exec_commands(ip, cmds, mode)
        ok = True
    except Exception as e:
        out, ok = "执行失败：%s" % e, False
        # 网页操作失败 → 立即推送钉钉群机器人（不等日报）
        notify_switch_fail(ip, d.get("name") or d.get("code") or "", mode, cmds, out)
    if ok and mode == "config":
        # 命令执行了但设备报错（% 开头行）也算操作失败
        errs = _cli_err_lines(out)
        if errs:
            ok = False
            out = out + "\n[平台] 设备返回错误：%s" % errs
            notify_switch_fail(ip, d.get("name") or d.get("code") or "", mode, cmds,
                               "设备报错：%s" % errs)
    _audit("cli_" + mode, ip, "\n".join(cmds) + "\n---- 回显 ----\n" + out[-4000:], ok)
    return jsonify({"ok": ok, "output": out[-16000:]})


@app.route("/vlan")
@login_required
def vlan_view():
    """3D VLAN 关系图：VLAN ↔ 交换机（承载）、VLAN ↔ 三层设备（网关）、VLAN ↔ VLAN（同设备可路由）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    g = {"vlans": [], "switches": [], "switch_edges": [], "route_edges": [],
         "pair_edges": [], "scanned_at": ""}
    err = ""
    try:
        import mon_vlan
        g = mon_vlan.graph()
    except Exception as exc:                                  # noqa: BLE001
        err = str(exc)[:200]
    payload = {
        "vlans": [{"id": v.get("id"), "name": v.get("name") or "",
                   "switches": v.get("switches") or [],
                   "gateway_host": v.get("gateway_host") or "",
                   "gateway_ip": v.get("gateway_ip") or "",
                   "ports_count": v.get("ports_count") or 0,
                   "tagged_count": v.get("tagged_count") or 0,
                   "untagged_count": v.get("untagged_count") or 0} for v in g.get("vlans") or []],
        "switches": [{"ip": s.get("ip"), "name": s.get("name") or "",
                      "role": s.get("role") or "", "location": s.get("location") or "",
                      "reach_ok": s.get("reach_ok"),
                      "reach_ms": s.get("reach_ms"),
                      "fdb": s.get("fdb") or 0, "access": s.get("access") or 0,
                      "level": s.get("level"), "has_vlan": s.get("has_vlan")}
                     for s in g.get("switches") or []],
        "switch_edges": g.get("switch_edges") or [],
        "route_edges": g.get("route_edges") or [],
        "pair_edges": g.get("pair_edges") or [],
        "switch_links": g.get("switch_links") or [],
    }
    dj = json.dumps(payload, ensure_ascii=True).replace("</", "<\\/")
    n_vlan = len(payload["vlans"])
    n_sw = len(payload["switches"])
    n_routed = len(payload["route_edges"])
    l3_hosts = len({e["host"] for e in payload["route_edges"]})
    scan_age = _e((g.get("scanned_at") or "-"))
    waitbox = ("<div class='flash err'>VLAN 数据读取失败：%s</div>" % _e(err)) if err else ""
    if not n_vlan and not err:
        waitbox = ("<div class='hintbox' id='arpwait'>还没有 VLAN 数据："
                   "后台每 6 小时采集一次交换机 VLAN（<code>display vlan brief</code> / "
                   "<code>display vlan all</code> + <code>display ip interface brief</code>）。"
                   "也可以手动执行 <code>collect.py vlan</code> 立即采集。</div>")
    ctrl = ("<div class='topobar'>"
            "<button class='tb ghost' type='button' id='btnrot'>⏸ 停止旋转</button>"
            "<button class='tb ghost' type='button' id='btnreset'>🎯 重置视角</button>"
            "<button class='tb ghost' type='button' id='btnlab'>🏷 隐藏标签</button>"
            "<button class='tb ghost' type='button' id='btnrouted'>🌐 只看有网关的 VLAN</button>"
            "<button class='tb ghost' type='button' id='btnclear'>✕ 取消筛选</button>"
            + ("<span class='muted'>共 <b>%d</b> 个 VLAN · <b>%d</b> 台设备 · "
               "三层网关 <b>%d</b> 个（分布在 %d 台设备）· 采集于 %s</span>"
               % (n_vlan, n_sw, n_routed, l3_hosts, scan_age))
            + "</div>")
    # 图例：带 data-k 的项可点（开/关该图层）；上联/下联两项只是说明，不参与开关
    legend = ("".join(
        "<span class='lg'%s title='%s'><i style='background:%s'></i>%s</span>"
        % ((" data-k='%s'" % k if k else ""),
           ("点击显示 / 隐藏该图层" if k else "只在「只看某台交换机」时出现"),
           c, n)
        for k, n, c in (("swOk", "🟢 交换机可达", "#22c55e"),
                        ("swBad", "🔴 交换机连不通", "#ff3b3b"),
                        ("carrier", "━ 承载（该设备有此 VLAN）", "#2dd4bf"),
                        ("route", "━ 三层网关（可路由）", "#2f9bff"),
                        ("pair", "━ VLAN 之间可互访", "#ffd166"),
                        ("", "↑ 上联（橙色，看交换机时）", "#ff9f43"),
                        ("", "↓ 下联（青色）", "#2dd4bf"))))
    vlan_opts = "".join(
        "<option value='%s'>VLAN %s%s · 承载 %s 台%s</option>"
        % (v.get("id"), v.get("id"),
           ("（%s）" % _e(v.get("name"))) if v.get("name")
           and v.get("name") != ("VLAN %s" % v.get("id")) else "",
           len(v.get("switches") or []),
           ("· 网关 %s" % _e(v.get("gateway_ip"))) if v.get("gateway_ip") else "· 无网关")
        for v in payload["vlans"])
    sw_opts = "".join(
        "<option value='%s'>%s（%s）%s</option>"
        % (sw_.get("ip"), _e(sw_.get("name") or sw_.get("ip")), _e(sw_.get("ip")),
           ("· %s" % _e(sw_.get("role"))) if sw_.get("role") else "")
        for sw_ in sorted(payload["switches"],
                          key=lambda x: (x.get("level") or 99, x.get("name") or "")))
    fltbar = ("<div class='vlanbar'>"
              "<label class='muted'>只看 VLAN：<select id='selvlan'>"
              "<option value=''>全部 VLAN</option>" + vlan_opts + "</select></label>"
              "<label class='muted'>只看交换机：<select id='selsw'>"
              "<option value=''>全部交换机</option>" + sw_opts + "</select></label>"
              "<span class='muted'>（选交换机后会画出它的上联 / 下联 / 平级链路）</span>"
              "<span id='vlanstat'></span></div>")
    note = ("<div class='hintbox'>🧩 <b>这张图看的是 VLAN 之间的关系</b>：<br>"
            "· 外圈 = 交换机（立体机箱，<b>绿=可达 / 红=连不通</b>，来自平台 ping）；<br>"
            "· 内圈上层 = VLAN 圆盘，<b>细线</b>表示「该交换机上存在这个 VLAN」；<br>"
            "· <b>蓝色粗管</b>= VLAN 的三层网关（该设备配了 Vlan-interface 地址，"
            "本 VLAN 的终端经它出网）；<br>"
            "· <b>黄色弧线</b>= 同一台设备同时担任两个 VLAN 的网关 → 这两个 VLAN 之间可互相访问；<br>"
            "· 点 VLAN 圆盘看「哪些交换机承载它 + 网关地址」，点交换机看「它承载了哪些 VLAN」。<br>"
            "🎛 <b>图例可点</b>：点图例项就显示 / 隐藏那一层（交换机可达 / 连不通、承载线、"
            "三层网关、VLAN 互访）；<br>"
            "🎯 <b>只看某个 VLAN</b>：下方「只看 VLAN」下拉 → 只留它的圆盘、承载它的交换机"
            "和它的网关 / 互访线，镜头自动拉近；<br>"
            "🔀 <b>只看交换机的上下层</b>：下方「只看交换机」下拉 → 按角色层级画出"
            "<b>上联（橙）</b>/ <b>下联（青）</b>/ 平级（灰）链路，右侧面板列出每条的"
            "<b>本端→对端端口与互测时延</b>，以及它承载的 VLAN、下挂终端数。<br>"
            "数据来自交换机实测（display vlan brief / display vlan all + display ip interface brief），"
            "含 tagged / untagged 端口统计。</div>")
    body = (f"<h2>🧩 VLAN 3D 关系图（{n_vlan} 个 VLAN / {n_sw} 台设备）"
            f"<a class='btn-sm' href='/domain/switch' style='margin-left:10px'>← 交换机</a>"
            f"<a class='btn-sm' href='/topo' style='margin-left:6px'>3D 网络拓扑</a></h2>"
            f"{waitbox}{note}{ctrl}"
            "<div class='c3dwrap'><div id='c3d'></div>"
            "<div id='tip3d' class='tip3d'></div>"
            "<div id='info3d' class='info3d'></div></div>"
            f"<div class='legend'>{legend}</div>"
            f"{fltbar}"
            "<script src='/static/three.min.js'></script>"
            "<script src='/static/OrbitControls.js'></script>"
            f"<script>window.VLAN_DATA = {dj};</script>"
            f"<script>window.VLAN_RINGS = {max(1, (n_vlan + 11) // 12)};</script>"
            f"<script>{VLAN_JS}</script>")
    return page("VLAN 3D 关系图", body, "vlan")


@app.route("/topo")
@login_required
def topo_view():
    """3D 网络拓扑：按《交换机密码.xlsx》的物理位置分区，链路来自 LLDP 实测。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    # ① 先读「预存拓扑」（库里的静态结构）→ 秒开，不用等 160 秒的实时扫描
    pre = mon_traffic.read_topo()
    nodes, links = pre.get("nodes") or [], pre.get("links") or []
    scan_ts = pre.get("scanned_at") or ""
    scan_age, scan_changed = pre.get("age_min"), pre.get("changed") or 0
    data = {}
    if not nodes:
        # 库里还没有预存（首次部署）→ 回退到实时缓存 / 触发采集
        data, _age = mon_traffic.read_cache()
        topo = (data or {}).get("topo") or {}
        nodes, links = topo.get("nodes") or [], topo.get("links") or []
    force = bool(request.args.get("refresh"))
    running = mon_traffic.refreshing()
    need_scan = force or scan_age is None or scan_age > (mon_traffic.CACHE_TTL / 60.0)
    if need_scan and not running:
        mon_traffic.refresh_async()
        running = True
    waitbox = ""
    if not nodes:
        err = mon_traffic.last_error()
        waitbox = ("<div class='hintbox' id='arpwait'>首次生成拓扑预存（%s）… 约需 2~3 分钟，"
                   "完成后本页自动刷新；之后打开都是秒开。</div>"
                   % ("采集进行中" if running else "排队中"))
        if err:
            waitbox += ("<div class='flash err'>上次采集失败：%s<br>"
                        "（若刚重启过服务，可能残留采集锁；等待 6 分钟内自动释放后重试即可）</div>"
                        % _e(err))
    payload = {
        "nodes": [{"id": n.get("id"), "ip": n.get("ip"), "name": n.get("name") or "",
                   "code": n.get("code") or "", "role": n.get("role") or "",
                   "location": n.get("location") or "", "model": n.get("model") or "",
                   "ports": n.get("ports") or "", "fdb": n.get("fdb") or 0,
                   "access": n.get("access") or 0,
                   # 连通性：1 可达(绿) / 0 连不通(红) / None 未探测
                   "reach_ok": n.get("reach_ok"), "reach_ms": n.get("reach_ms"),
                   "reach_at": n.get("reach_at") or ""} for n in nodes],
        "links": [{"a": l.get("a"), "b": l.get("b"), "a_port": l.get("a_port") or "",
                   "b_port": l.get("b_port") or "",
                   # 双向互测：都通=蓝线，任一侧不通=红线，未测=灰线
                   "a2b_ok": l.get("a2b_ok"), "b2a_ok": l.get("b2a_ok"),
                   "a2b_ms": l.get("a2b_ms"), "b2a_ms": l.get("b2a_ms"),
                   "tested_at": l.get("tested_at") or "",
                   "test_detail": l.get("test_detail") or ""} for l in links],
    }
    dj = json.dumps(payload, ensure_ascii=True).replace("</", "<\\/")
    # 连通性/链路图例（放在最前，这是要看的主要信息）
    stat_row = {}
    try:
        import mon_linkcheck
        stat_row = mon_linkcheck.summary()
    except Exception:                                        # noqa: BLE001
        stat_row = {}
    sn, sl = stat_row.get("nodes") or {}, stat_row.get("links") or {}

    def _netstat_html(sn_, sl_):
        """可达性 + 链路互测统计条（用列表拼接，避免 %-format 参数对不上）。"""
        segs = ["<span class='muted'>"]
        segs.append("设备 <b style='color:#22c55e'>可达 %s</b>/%s" % (sn_.get("ok", 0),
                                                                    sn_.get("total", 0)))
        if sn_.get("bad"):
            segs.append(" ｜ <b style='color:#ff3b3b'>不通 %s</b>" % sn_["bad"])
        segs.append(" ｜ 链路 <b style='color:#2f9bff'>通 %s</b>/%s" % (sl_.get("up", 0),
                                                                      sl_.get("total", 0)))
        if sl_.get("down"):
            segs.append(" ｜ <b style='color:#ff3b3b'>不通 %s</b>" % sl_["down"])
        unk = int(sl_.get("total", 0)) - int(sl_.get("up", 0)) - int(sl_.get("down", 0))
        if unk:
            segs.append(" ｜ 未测 %s" % unk)
        if sl_.get("at"):
            segs.append(" ｜ 互测于 %s" % _e(sl_["at"]))
        if sn_.get("at"):
            segs.append(" ｜ 探测于 %s" % _e(sn_["at"]))
        segs.append("</span>")
        return "".join(segs)
    _lg1 = "".join("<span class='lg'><i style='background:%s'></i>%s</span>" % (c, n)
                   for n, c in (("🟢 设备可达（平台 ping 通）", "#22c55e"),
                                ("🔴 设备连不通", "#ff3b3b"),
                                ("━ 链路通（双向互测都通）", "#2f9bff"),
                                ("━ 链路不通", "#ff3b3b"),
                                ("━ 未互测", "#94a3b8")))
    _lg2 = "".join("<span class='lg'><i style='background:%s'></i>%s</span>" % (c, n)
                   for n, c in (("🛡 防火墙", "#ff5c68"), ("🖧 核心", "#ffa23e"),
                                ("📡 无线控制器", "#2bf5b6"), ("🖧 汇聚", "#12b7ff"),
                                ("🗄 服务器/代码", "#38bdf8"),
                                ("🖧 接入/⚡POE", "#2dd4bf"), ("🖥 展厅汇聚", "#f472b6")))
    legend = _lg1 + _lg2
    ctrl = ("<div class='topobar'>"
            "<button class='tb ghost' type='button' id='btnrot'>⏸ 停止旋转</button>"
            "<button class='tb ghost' type='button' id='btnreset'>🎯 重置视角</button>"
            "<button class='tb ghost' type='button' id='btnlab'>🏷 隐藏标签</button>"
            "<label class='muted'>只看位置 <select id='selloc'><option value=''>全部</option>"
            "</select></label>"
            + ("<span class='muted'>预存数据扫描于 <b>%s</b>（%s）%s</span>"
               % (_e(scan_ts or "-"),
                  ("%s 分钟前" % scan_age) if scan_age is not None else "首次",
                  ("；上轮<b>结构变化</b> %d 项" % scan_changed) if scan_changed
                  else "；结构无变化"))
            + _netstat_html(sn, sl)
            + "</div>")
    note = ("<div class='hintbox'>⚡ <b>页面秒开</b>：拓扑结构（设备、位置、链路）预存在数据库里，"
            "打开页面直接用预存数据渲染，<b>不再实时扫描全部设备</b>；"
            "鼠标移到设备上时，再拿该设备与数据库现况<b>逐项比对</b>，"
            "有差异会就地更新预存数据并在详情面板标出「已同步」。"
            "结构变化由后台扫描（每 %d 分钟）自动落库更新。<br>"
            "🖱 <b>左键拖动</b>旋转 · <b>滚轮</b>缩放 · <b>右键拖动</b>平移 · "
            "<b>点设备</b>看详情与直连链路 · <b>双击设备</b>直达它的 3D 端口面板。<br>"
            "服务器A01/A02/A03 三台机柜已合并为同一个「<b>服务器机房</b>」区域（大底板框在一起），"
            "A区 / B区 / 展厅各自独立成区；设备是立体机箱（端口排 / 指示灯 / 天线 / 机架）。<br>"
            "<b>连通性</b>：平台侧 ping 每台设备，<b>能连通=绿色</b>、<b>连不通=红色</b>（未探测保持角色色）；<br>"
            "<b>链路</b>：交换机之间<b>定时互相 ping 验证</b>（A→B 与 B→A 双向），"
            "<b>双向都通=蓝线</b>、<b>任一侧不通=红线</b>、未测=灰线；"
            "详情面板里能看到两个方向的实测时延与互测时间。<br>"
            "底座高度按该交换机下挂终端数变化。"
            "在详情面板点「🔌 3D 端口面板」可下钻到端口级（实时 up/down 与端口状态）。</div>"
            % (mon_traffic.CACHE_TTL // 60))
    body = (f"<h2>🧭 3D 网络拓扑（{len(nodes)} 台设备 / {len(links)} 条链路）"
            f"<a class='btn-sm' href='/topo?refresh=1' style='margin-left:10px'>🔄 重新扫描</a>"
            f"<a class='btn-sm' href='/domain/switch' style='margin-left:6px'>← 交换机</a></h2>"
            f"{waitbox}{note}{ctrl}"
            "<div class='c3dwrap'><div id='c3d'></div>"
            "<div id='tip3d' class='tip3d'></div>"
            "<div id='info3d' class='info3d'></div></div>"
            f"<div class='legend'>{legend}</div>"
            "<script src='/static/three.min.js'></script>"
            "<script src='/static/OrbitControls.js'></script>"
            f"<script>window.TOPO_DATA = {dj};</script>"
            f"<script>{TOPO_JS}</script>"
            f"<script>{ARP_PAGE_JS}</script>")
    return page("3D 网络拓扑", body, "topo")


@app.route("/api/topo/node")
@api_login_required
def api_topo_node():
    """单个节点：先给预存数据，再与数据库现况比对；不一致则更新预存并回显差异。"""
    if not can_read("switch"):
        return jsonify({"ok": False, "message": "403：需要交换机查看权限"}), 403
    ip = (request.args.get("ip") or "").strip()
    if not ip:
        return jsonify({"ok": False, "message": "缺少 ip 参数"}), 400
    node, changed, live = mon_traffic.compare_node(ip)
    return jsonify({"ok": True, "ip": ip, "node": node, "live": live,
                    "changed": changed,
                    "missing": bool(node.get("missing")),
                    "checked_at": datetime.now().strftime("%H:%M:%S")})


@app.route("/alerts")
@login_required
def alerts_view():
    """告警中心：机器人与网页共用同一份告警台账，支持人工确认闭环。"""
    doms = [d for d in DOMAIN_CN if can_read(d)]
    if not doms:
        flash("当前账号没有任何设备域的查看权限")
        return redirect(url_for("home"))
    ph = ",".join(["%s"] * len(doms))
    # 从整网架构点过来时的定位参数：?device=<device_id> 精确按设备，
    # 或 ?q=<名称/IP> 模糊匹配。两者都同时作用于「未恢复」与「最近恢复」两张表。
    _dev = (request.args.get("device") or "").strip()
    _kw = (request.args.get("q") or "").strip()
    extra, extra_args = "", []
    if _dev.isdigit():
        extra += " AND a.device_id = %s"
        extra_args.append(int(_dev))
    elif _kw:
        extra += " AND (d.name LIKE %s OR d.host LIKE %s OR a.title LIKE %s)"
        like = "%" + _kw + "%"
        extra_args += [like, like, like]
    live = q("""SELECT a.*, d.name dev_name, d.host dev_host FROM alert_event a
                LEFT JOIN device d ON d.id = a.device_id
                WHERE a.status IN ('firing','acked') AND a.domain IN (""" + ph + """)"""
             + extra + """
                ORDER BY FIELD(a.level,'critical','warn','warning','info'),
                         a.started_at DESC LIMIT 200""", tuple(doms) + tuple(extra_args))
    recent = q("""SELECT a.*, d.name dev_name, d.host dev_host FROM alert_event a
                  LEFT JOIN device d ON d.id = a.device_id
                  WHERE a.status = 'resolved' AND a.domain IN (""" + ph + """)"""
               + extra + """
                  ORDER BY a.resolved_at DESC LIMIT 80""", tuple(doms) + tuple(extra_args))
    # 提示条用的设备名（优先用库里的真实名称）
    _filter_label = ""
    if _dev.isdigit():
        _dn = q("SELECT name, host FROM device WHERE id=%s", (int(_dev),), one=True)
        _filter_label = "设备「%s」" % (_dn["name"] or _dn["host"] if _dn else _dev)
    elif _kw:
        _filter_label = "关键字「%s」" % _kw

    # 手工屏蔽：命中「设备+类别」或「整台设备」的告警不推送机器人（网页照常展示）
    import mon_alert
    _mute_keys = mon_alert.active_mute_keys()
    _mute_rows = [m for m in _mute_active_rows() if can_read(m["domain"])]

    def push_cn(a):
        pre = ("<span class='pill warn'>🔇 已屏蔽</span>"
               if mon_alert.alert_muted(a, _mute_keys) else "")
        if a["status"] == "acked":
            return pre + ("<span class='pill acked'>👌 已确认</span>"
                          "<div class='muted' style='font-size:11px'>%s 由 %s</div>"
                          % (_e(a["acked_at"] or ""), _e(a["acked_by"] or "")))
        if a.get("pushed_at"):
            okc = "" if a.get("push_ok") else "（发送失败）"
            return pre + ("<span class='pill ok'>✅ 已推送机器人</span>"
                          "<div class='muted' style='font-size:11px'>%s%s</div>"
                          % (_e(a["pushed_at"]), okc))
        return pre + "<span class='pill warn'>⏳ 待推送</span>"

    lrows = ""
    for a in live:
        lv = a["level"] or "warn"
        cls = "bad" if lv == "critical" else ("warn" if lv in ("warn", "warning") else "unk")
        act = ""
        ck = ""
        if a["status"] == "firing" and can_write(a["domain"]):
            ck = ("<input type='checkbox' class='alck' value='%d' onchange='alCount()'>"
                  % a["id"])
            act = ("<button class='btn-sm' onclick=\"return alAck(%d, this)\">👌 确认</button>"
                   % a["id"])
            if mon_alert.alert_muted(a, _mute_keys):
                act += (" <button class='btn-sm btn-ok' "
                        "onclick=\"return alUnmute(0, %d, this)\" title='取消屏蔽，恢复推送机器人'>"
                        "🔊 取消屏蔽</button>" % a["id"])
            else:
                act += (" <button class='btn-sm' "
                        "onclick=\"return alMute(%d, this)\" title='屏蔽期内相关告警不推送机器人'>"
                        "🔇 屏蔽</button>" % a["id"])
        elif a["status"] == "firing":
            act = "<span class='muted'>需修改权限</span>"
        lrows += ("<tr data-al='1' data-lv='%s'><td>%s</td>"
                  "<td><span class='pill %s'>%s</span></td>"
                  "<td class='muted'>%s</td><td>%s</td><td class='muted'>%s</td>"
                  "<td>%s%s</td><td class='muted'>%s</td><td class='alrow-act'>%s</td></tr>"
                  % (_e(lv), ck,
                     cls, _e(LEVEL_CN.get(lv, lv)),
                     _e(a["started_at"] or ""),
                     _e(a["dev_name"] or "-"),
                     _e(DOMAIN_CN.get(a["domain"], a["domain"])),
                     _e(a["title"] or ""),
                     ("<div class='muted' style='font-size:12px'>%s</div>" % _e((a["detail"] or "")[:160]))
                     if a.get("detail") else "",
                     push_cn(a), act))
    rrows = ""
    for a in recent:
        lv = a["level"] or "warn"
        cls = "bad" if lv == "critical" else ("warn" if lv in ("warn", "warning") else "unk")
        rrows += ("<tr><td><span class='pill %s'>%s</span></td><td class='muted'>%s</td>"
                  "<td>%s</td><td class='muted'>%s</td><td class='muted'>%s</td>"
                  "<td class='muted'>%s</td></tr>"
                  % (cls, _e(LEVEL_CN.get(lv, lv)), _e(a["started_at"] or ""),
                     _e(a["dev_name"] or "-"), _e(a["title"] or ""),
                     _e(a["resolved_at"] or ""),
                     "✅ 已推送" if a.get("resolved_pushed_at") else (
                         "—（告警未推送过）" if not a.get("pushed_at") else "⏳ 恢复通知待推送")))
    n_fire = sum(1 for a in live if a["status"] == "firing")
    n_ack = sum(1 for a in live if a["status"] == "acked")
    n_pend = sum(1 for a in live if a["status"] == "firing" and not a.get("pushed_at"))
    kpi = ("<div class='kpi'>"
           "<div class='card'><div class='sub'>未恢复</div><div class='big'>%d</div></div>"
           "<div class='card'><div class='sub'>已人工确认</div><div class='big'>%d</div></div>"
           "<div class='card'><div class='sub'>待推送机器人</div><div class='big'>%d</div></div>"
           "<div class='card'><div class='sub'>近 7 天已恢复</div><div class='big'>%d</div></div>"
           "<div class='card'><div class='sub'>🔇 屏蔽中</div><div class='big'>%d</div></div>"
           "</div>") % (n_fire, n_ack, n_pend, len(recent), len(_mute_rows))
    # 屏蔽中的清单（可在此取消；告警已恢复/消失后仍能从这里取消）
    mrows = ""
    for m in _mute_rows:
        scope_cn = "整台设备" if m["scope"] == "dev" else "设备 + 类别"
        kind_cn = "（不限类别）" if m["scope"] == "dev" else (m["kind"] or "-")
        exp_cn = str(m["expire_at"]) if m.get("expire_at") else "长期（需手工取消）"
        mact = ("<button class='btn-sm btn-ok' onclick=\"return alUnmute(%d, 0, this)\">"
                "🔊 取消屏蔽</button>" % m["id"]) if can_write(m["domain"]) \
            else "<span class='muted'>需修改权限</span>"
        mrows += ("<tr><td>%s</td><td class='muted'>%s</td><td>%s</td>"
                  "<td class='muted'>%s</td><td class='muted'>%s</td>"
                  "<td class='muted'>%s</td><td class='alrow-act'>%s</td></tr>"
                  % (_e(m["dev_name"] or "-"), _e(DOMAIN_CN.get(m["domain"], m["domain"])),
                     _e(scope_cn), _e(kind_cn), _e(exp_cn), _e(m["by_user"] or "-"), mact))
    mute_html = ""
    if mrows:
        mute_html = ("<h2>🔇 屏蔽中（相关告警不推送机器人）</h2>"
                     "<table><thead><tr><th style='width:18%'>对象</th>"
                     "<th style='width:10%'>域</th><th style='width:12%'>范围</th>"
                     "<th style='width:14%'>类别</th><th style='width:16%'>到期</th>"
                     "<th style='width:10%'>操作人</th><th style='width:12%'>操作</th>"
                     "</tr></thead><tbody>" + mrows + "</tbody></table>")
    body = (
        "<h2>🔔 告警中心"
        "<a class='btn-sm' href='/alerts' style='margin-left:10px'>🔄 刷新</a></h2>"
        "<div class='hintbox'>机器人推送与网页共用同一份告警台账："
        "采集器发现异常后<b>每分钟</b>把未推送的告警发到钉钉机器人，并在本页显示"
        "「已推送 / 待推送」；在网页点<b>👌 确认</b>后，机器人不再重复推送，"
        "并可同时在群里发一条「已人工确认」通知 —— 形成双向闭环。<br>"
        "点<b>🔇 屏蔽</b>可让<b>相关告警不再推送机器人</b>（范围可选「该设备这类告警」"
        "或「整台设备」）：屏蔽期内网页告警中心照常记录，到期或点"
        "<b>🔊 取消屏蔽</b>后恢复推送。</div>"
        + kpi +
        (("<div class='hintbox' style='border-color:#ffb648;color:#ffd9a0'>"
          "🔎 已从整网架构定位到 %s，下面只显示与该对象相关的告警"
          "（未恢复 %d 条 / 最近恢复 %d 条）。"
          "<a class='btn-sm' href='/alerts' style='margin-left:8px'>✕ 清除筛选，查看全部</a>"
          "</div>") % (_e(_filter_label), len(live), len(recent)) if _filter_label else "") +
        "<div class='lvfilter'>"
        "<button class='btn-sm' onclick='alFilter(\"\")'>全部</button>"
        "<button class='btn-sm' onclick='alFilter(\"critical\")'>仅严重</button>"
        "<button class='btn-sm' onclick='alFilter(\"warn\")'>仅预警</button>"
        "<span style='margin-left:auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
        "<label style='display:flex;gap:5px;align-items:center;font-size:12.5px;color:#8fb4dd'>"
        "<input type='checkbox' id='alnotify' checked style='width:auto'>确认后发群通知</label>"
        "<button class='btn-sm btn-ok' onclick='return alBatch(this)'>"
        "👌 批量确认（已选 <span id='alckn'>0</span> 条）</button>"
        "</span>"
        "</div>"
        "<table><thead><tr><th style='width:4%'>"
        "<input type='checkbox' id='alckall' title='全选/全不选' onchange='alTickAll(this)'>"
        "</th><th style='width:7%'>级别</th><th style='width:11%'>开始时间</th>"
        "<th style='width:16%'>对象</th><th style='width:9%'>类别</th><th>告警内容</th>"
        "<th style='width:15%'>推送状态</th><th style='width:9%'>操作</th></tr></thead>"
        "<tbody>" + (lrows or "<tr><td colspan=8 class='muted'>当前没有未恢复的告警 🎉</td></tr>")
        + "</tbody></table>"
        + mute_html +
        "<h2>最近已恢复</h2>"
        "<table><thead><tr><th style='width:7%'>级别</th><th style='width:11%'>告警时间</th>"
        "<th style='width:16%'>对象</th><th>告警内容</th><th style='width:11%'>恢复时间</th>"
        "<th style='width:13%'>恢复通知</th></tr></thead><tbody>"
        + (rrows or "<tr><td colspan=6 class='muted'>暂无记录</td></tr>")
        + "</tbody></table>"
        "<script>" + ALERT_PAGE_JS + "</script>")
    return page("告警中心", body, "alerts")


_ACK_TPL = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>告警确认 · 统一运维平台</title><link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="icon" type="image/png" sizes="192x192" href="/favicon-192.png"><link rel="icon" type="image/x-icon" href="/favicon.ico" sizes="any"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><meta name="theme-color" content="#04122e"><style>
body{margin:0;background:linear-gradient(160deg,#04122e,#062045 55%,#04122e);
 color:#d7e6f7;font-family:-apple-system,BlinkMacSystemFont,"Microsoft YaHei",sans-serif}
.ackbox{max-width:600px;margin:8vh auto;padding:26px 28px;border-radius:16px;
 background:linear-gradient(165deg,#07203f,#04142c);border:1px solid rgba(41,201,255,.35);
 box-shadow:0 20px 50px rgba(0,0,0,.5)}
.ico{font-size:44px;line-height:1}
h2{margin:12px 0 8px;font-size:20px}
.row{margin-top:6px;font-size:13.5px;color:#9db8d9}
.row b{color:#eaf6ff;font-weight:600}
.note{margin-top:12px;font-size:13px;color:#ffb648}
.go{display:inline-block;margin-top:18px;padding:9px 16px;border-radius:9px;
 background:rgba(41,201,255,.16);border:1px solid rgba(41,201,255,.5);color:#eaf6ff;
 text-decoration:none;font-size:13.5px}
</style></head><body><div class="ackbox">
<div class="ico">{{ICO}}</div><h2>{{HEAD}}</h2>{{ROWS}}{{NOTE}}
<a class="go" href="{{URL}}">打开告警中心 →</a>
<div class="row" style="margin-top:14px;font-size:12px">{{TIP}}</div>
</div></body></html>"""


def _ack_page(ok, head, rows, note="", tip=""):
    """钉钉按钮确认结果页（独立页面：钉钉客户端里没有平台会话，也不加载站内样式）。

    模板用 {{XXX}} 占位 + replace 拼装：CSS 里有 % 号，用 %-format 很容易数错占位符
    （本站踩过：少传一个参数直接 500，页面白给）。
    """
    inner = ("<div class='note'>{}__NOTE__</div>"
             .replace("{}__NOTE__", _e(note))) if note else ""
    html = _ACK_TPL
    for key, val in (("{{ICO}}", "✅" if ok else "⚠️"),
                     ("{{HEAD}}", head),
                     ("{{ROWS}}", "".join("<div class='row'>%s：<b>%s</b></div>"
                                          % (_e(k), _e(v)) for k, v in rows if v)),
                     ("{{NOTE}}", inner),
                     ("{{URL}}", ("%s/alerts" % PLATFORM_URL) if PLATFORM_URL else "/alerts"),
                     ("{{TIP}}", tip or "本页可直接关闭；网站「告警中心」的状态与此处一致。")):
        html = html.replace(key, val)
    return Response(html, mimetype="text/html")


@app.route("/api/domain/devices")
@api_login_required
def api_domain_devices():
    """某设备域的设备明细（总览卡片点数字后弹窗用）。

    参数：dom=设备域；status=状态过滤（可空）；q=关键词（设备名/IP/位置/型号）。
    状态口径与 dom_counts() 卡片统计完全一致：device_status.status='acked'
    （人工已确认）在统计上并入正常，这里同样并入，并回带 status_raw 供对照。
    """
    dom = (request.args.get("dom") or "").strip()
    if dom not in DOMAIN_CN:
        return jsonify({"ok": False, "message": "未知设备域：%s" % (dom or "空")}), 400
    if not can_read(dom):
        return jsonify({"ok": False, "message": "403：需要「%s」的查看权限"
                        % PERM_CN.get(dom, dom)}), 403
    want = (request.args.get("status") or "").strip()
    kw = (request.args.get("q") or "").strip().lower()
    rows = q("""SELECT d.id, d.code, d.name, d.host, d.location, d.model_hint,
                       s.status, s.status_text, s.last_seen, s.updated_at
                FROM device d LEFT JOIN device_status s ON s.device_id = d.id
                WHERE d.domain = %s AND d.enabled = 1
                ORDER BY FIELD(s.status,'bad','offline','warn','ok','unknown'),
                         d.sort_order, d.id""", (dom,))
    counts, items = {}, []
    for r in rows:
        raw = (r["status"] or "unknown")
        eff = "ok" if raw == "acked" else raw
        counts[eff] = counts.get(eff, 0) + 1
        if want and eff != want:
            continue
        if kw:
            hay = " ".join(str(r.get(x) or "")
                           for x in ("name", "code", "host", "location", "model_hint")).lower()
            if kw not in hay:
                continue
        items.append({
            "id": r["id"],
            "name": r["name"] or r["code"] or ("#%s" % r["id"]),
            "code": r["code"] or "",
            "host": r["host"] or "",
            "location": r["location"] or "",
            "model": r["model_hint"] or "",
            "status": eff,
            "status_raw": raw,
            "status_cn": STATUS_CN.get(eff, eff),
            "status_text": r["status_text"] or "",
            "last_seen": str(r["last_seen"] or r["updated_at"] or "")[:19],
            "url": "/device/%s" % r["id"],
        })
    return jsonify({"ok": True, "dom": dom, "dom_cn": DOMAIN_CN[dom], "status": want,
                    "q": kw, "total": len(items), "all": len(rows),
                    "counts": counts, "items": items})


@app.route("/alerts/confirm")
def alerts_confirm():
    """钉钉群机器人卡片上「✅ 确认」按钮的落地点（免登录，签名 + 有效期校验）。

    为什么免登录：按钮在钉钉客户端里打开，那里没有平台会话。
    安全性：链接由服务端用 secret_key 签名（mon_alert.confirm_token），
    参数被改动 / 链接过期都会被拒；该入口**只能**把某条告警置为已确认，
    不接受任何其他动作，所以放进 PUBLIC_PATHS 是安全的。

    确认写的是 alert_event.status='acked'（与网页「👌 确认」同一张表），
    因此网站告警中心会同步显示「👌 已确认 / 由 钉钉按钮」，形成机器人↔网页闭环。
    """
    raw_id = request.args.get("id")
    ok, why = mon_alert.verify_confirm(raw_id, request.args.get("exp"), request.args.get("s"))
    try:
        aid = int(raw_id or 0)
    except Exception:                                          # noqa: BLE001
        aid = 0
    if not ok:
        return _ack_page(False, "无法确认这条告警", [], note=why,
                         tip="如需人工确认，请登录平台打开「告警中心」操作。")
    a = q("""SELECT a.*, d.name dev_name, d.host dev_host FROM alert_event a
             LEFT JOIN device d ON d.id = a.device_id WHERE a.id = %s""", (aid,), one=True)
    if not a:
        return _ack_page(False, "告警记录不存在", [("#%s" % aid, "")],
                         note="该告警可能已被清理（告警记录保留 7 天）。")
    base = [("告警内容", a.get("title") or ""),
            ("对象", (a.get("dev_name") or "-")
             + (("（%s）" % a["dev_host"]) if a.get("dev_host") else "")),
            ("类别", "%s ｜ %s" % (DOMAIN_CN.get(a.get("domain"), a.get("domain") or "-"),
                                 mon_alert.kind_label(a.get("kind")))),
            ("级别", LEVEL_CN.get(a.get("level"), a.get("level") or "-")),
            ("告警时间", a.get("started_at"))]
    if a["status"] == "acked":
        return _ack_page(True, "这条告警此前已确认", base,
                         note="确认时间：%s ｜ 确认人：%s"
                              % (a.get("acked_at") or "-", a.get("acked_by") or "-"))
    if a["status"] != "firing":
        return _ack_page(True, "无需确认", base,
                         note="该告警已%s。" % ("恢复" if a["status"] == "resolved" else "结束"))
    ex("UPDATE alert_event SET status='acked', acked_by=%s, acked_at=NOW() WHERE id=%s",
       ("钉钉按钮", aid))
    try:
        _audit("alert_ack_dingtalk", "#%s" % aid,
               "%s ｜ %s" % (a.get("title") or "", (a.get("detail") or "")[:400]), True)
    except Exception:                                          # noqa: BLE001
        pass
    try:                      # 回群通知（默认关，可用 alert_push.notify_on_confirm 打开）
        mon_alert.notify_confirmed(a, by="钉钉按钮")
    except Exception:                                          # noqa: BLE001
        pass
    t = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return _ack_page(True, "已确认（网页同步显示已确认）", base,
                     note="确认时间：%s ｜ 确认人：钉钉按钮" % t,
                     tip="网站上该告警已标为「👌 已确认」，机器人不再重复推送。")


@app.route("/alerts/ack", methods=["POST"])
@login_required
def alerts_ack():
    """人工确认告警（需该告警所属域的修改权限），可选同步通知机器人。"""
    j = request.get_json(silent=True) or {}
    try:
        aid = int(j.get("id") or 0)
    except Exception:
        aid = 0
    a = q("SELECT * FROM alert_event WHERE id=%s", (aid,), one=True)
    if not a:
        return jsonify({"ok": False, "message": "告警不存在"}), 404
    if not can_write(a["domain"]):
        return jsonify({"ok": False, "message": "403：需要「%s」的修改权限"
                        % PERM_CN.get(a["domain"], a["domain"])}), 403
    if a["status"] == "resolved":
        return jsonify({"ok": False, "message": "该告警已恢复，无需确认"})
    u = current_user()
    ex("UPDATE alert_event SET status='acked', acked_by=%s, acked_at=NOW() WHERE id=%s",
       (u["username"], aid))
    _audit("alert_ack", (a["title"] or "")[:120], "ack by %s" % u["username"], True)
    cache_bump("device")
    note = ""
    if j.get("notify"):
        try:
            import mon_alert
            d = q("SELECT name FROM device WHERE id=%s", (a["device_id"],), one=True) or {}
            ok, r = mon_alert.send_markdown(
                "👌 告警已人工确认",
                "### 👌 **告警已人工确认**\n\n- **对象**：%s\n- **告警**：%s\n"
                "- **确认人**：%s\n- **时间**：%s\n"
                % (d.get("name") or "-", a["title"],
                   u["username"], datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            note = "已发送群通知" if ok else ("群通知发送失败：%s" % r)
        except Exception as e:                                # noqa: BLE001
            note = "群通知异常：%s" % e
    return jsonify({"ok": True, "message": "已确认" + (("；" + note) if note else "")})


@app.route("/alerts/ack_batch", methods=["POST"])
@login_required
def alerts_ack_batch():
    """批量人工确认：只处理当前账号有修改权限域的告警；发一条汇总群通知。"""
    j = request.get_json(silent=True) or {}
    try:
        ids = [int(x) for x in (j.get("ids") or [])][:200]
    except Exception:
        ids = []
    ids = list(dict.fromkeys(ids))
    notify = bool(j.get("notify"))
    if not ids:
        return jsonify({"ok": False, "message": "请先勾选要确认的告警"})
    u = current_user()
    acked, skipped = [], []
    for aid in ids:
        a = q("SELECT * FROM alert_event WHERE id=%s", (aid,), one=True)
        if not a:
            skipped.append("#%s 不存在" % aid)
            continue
        if a["status"] == "resolved":
            skipped.append("#%s 已恢复" % aid)
            continue
        if not can_write(a["domain"]):
            skipped.append("#%s 无「%s」修改权限" % (aid, PERM_CN.get(a["domain"], a["domain"])))
            continue
        ex("UPDATE alert_event SET status='acked', acked_by=%s, acked_at=NOW() WHERE id=%s",
           (u["username"], aid))
        d = q("SELECT name FROM device WHERE id=%s", (a["device_id"],), one=True) or {}
        acked.append((aid, d.get("name") or "-", a["title"] or ""))
    note = ""
    if acked:
        _audit("alert_ack_batch", "%d 条" % len(acked),
               "ids=" + ",".join(str(x[0]) for x in acked)[:400], True)
        cache_bump("device")
        if notify:
            try:
                import mon_alert
                rows_md = "\n".join("- **%s**：%s" % (dn, ti[:60])
                                     for _, dn, ti in acked[:15])
                if len(acked) > 15:
                    rows_md += "\n- …等共 %d 条" % len(acked)
                ok, r = mon_alert.send_markdown(
                    "👌 告警已批量人工确认",
                    "### 👌 **告警已批量人工确认**（%d 条）\n\n%s\n\n"
                    "- **确认人**：%s\n- **时间**：%s"
                    % (len(acked), rows_md, u["username"],
                       datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                note = "已发群汇总通知" if ok else ("群通知发送失败：%s" % r)
            except Exception as e:                            # noqa: BLE001
                note = "群通知异常：%s" % e
    msg = ("已确认 %d 条" % len(acked)) if acked else "没有可确认的告警"
    if skipped:
        msg += "；跳过 %d 条（%s%s）" % (len(skipped), "；".join(skipped[:5]),
                                    "…" if len(skipped) > 5 else "")
    if note:
        msg += "；" + note
    return jsonify({"ok": bool(acked), "acked": len(acked), "message": msg})


# --------------------------------------------------------------------------
# 告警屏蔽（2026-09-30）
#
# 告警中心点「🔇 屏蔽」→ 写一行 alert_mute（域 / 设备 / 类别 + 有效期）；
# mon_alert.push_pending 推送时会排除命中的告警 → **屏蔽期内相关告警不再发到机器人**，
# 但网页告警中心照常记录与展示。点「🔊 取消屏蔽」写 canceled_at → 立即恢复推送。
# 两个维度：dev_kind（设备 + 类别）/ dev（整台设备，维护窗口用）。
# hours=0 表示长期屏蔽，只能手工取消。
# --------------------------------------------------------------------------
MUTE_HOUR_CHOICES = [1, 2, 4, 8, 24, 72]


def _mute_expire(hours: float):
    """hours>0 -> 到期时间字符串；hours<=0 -> None（长期，需手工取消）。"""
    if not hours or hours <= 0:
        return None
    from datetime import datetime as _dt, timedelta as _td
    return (_dt.now() + _td(hours=float(hours))).strftime("%Y-%m-%d %H:%M:%S")


def _mute_active_rows(limit: int = 200):
    """当前生效的屏蔽（未取消且未过期）。"""
    return q("""SELECT * FROM alert_mute
                WHERE canceled_at IS NULL AND (expire_at IS NULL OR expire_at > NOW())
                ORDER BY created_at DESC LIMIT %s""", (limit,))


@app.route("/alerts/mutes")
@login_required
def alerts_mutes():
    """当前生效的屏蔽列表（页面展示/排查用；只返回本账号有读权限的域）。"""
    rows = [r for r in _mute_active_rows() if can_read(r["domain"])]
    out = []
    for r in rows:
        out.append({k: (str(v) if hasattr(v, "strftime") else v) for k, v in r.items()})
    return jsonify({"ok": True, "items": out})


@app.route("/alerts/mute", methods=["POST"])
@login_required
def alerts_mute():
    """屏蔽某条告警对应的「相关告警」（设备+类别，或整台设备）。"""
    j = request.get_json(silent=True) or {}
    try:
        aid = int(j.get("id") or 0)
    except Exception:
        aid = 0
    a = q("SELECT * FROM alert_event WHERE id=%s", (aid,), one=True)
    if not a:
        return jsonify({"ok": False, "message": "告警不存在"}), 404
    if not can_write(a["domain"]):
        return jsonify({"ok": False, "message": "403：需要「%s」的修改权限"
                        % PERM_CN.get(a["domain"], a["domain"])}), 403
    scope = str(j.get("scope") or "dev_kind").strip().lower()
    if scope not in ("dev_kind", "dev"):
        scope = "dev_kind"
    try:
        hours = float(j.get("hours") or 0)
    except Exception:
        hours = 0.0
    hours = max(0.0, min(24 * 30, hours))                 # 0 = 长期，直到手工取消
    import mon_alert
    mkey = (mon_alert.mute_key_dev(a["domain"], a["device_id"]) if scope == "dev"
            else mon_alert.mute_key_dev_kind(a["domain"], a["device_id"], a["kind"]))
    u = current_user()
    reason = str(j.get("reason") or "")[:200]
    exp = _mute_expire(hours)
    # 同一 key 已生效 → 续期/覆盖，避免重复行
    old = q("""SELECT id FROM alert_mute WHERE mute_key=%s AND canceled_at IS NULL
               AND (expire_at IS NULL OR expire_at > NOW())""", (mkey,), one=True)
    d = q("SELECT name FROM device WHERE id=%s", (a["device_id"],), one=True) or {}
    dname = (d.get("name") or "")[:120]
    if old:
        ex("UPDATE alert_mute SET expire_at=%s, reason=%s, by_user=%s WHERE id=%s",
           (exp, reason, u["username"], old["id"]))
        verb = "已更新屏蔽"
    else:
        ex("""INSERT INTO alert_mute
              (domain, device_id, dev_name, kind, mute_key, scope, reason, by_user, expire_at)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
           (a["domain"], a["device_id"], dname, a["kind"] or "", mkey, scope,
            reason, u["username"], exp))
        verb = "已屏蔽"
    _audit("alert_mute", (a["title"] or "")[:120],
           "%s %s hours=%s by %s" % (scope, mkey, hours, u["username"]), True)
    cache_bump("device")
    till = ("至 %s" % exp) if exp else "长期（需手工取消）"
    return jsonify({"ok": True, "message": "%s：相关告警不再推送机器人（%s）" % (verb, till),
                    "mute_key": mkey})


@app.route("/alerts/unmute", methods=["POST"])
@login_required
def alerts_unmute():
    """取消屏蔽：按 mute_id，或按某条告警反查它命中的屏蔽。"""
    j = request.get_json(silent=True) or {}
    try:
        mid = int(j.get("mute_id") or 0) or None
    except Exception:
        mid = None
    if not mid:
        try:
            aid = int(j.get("id") or 0)
        except Exception:
            aid = 0
        a = q("SELECT * FROM alert_event WHERE id=%s", (aid,), one=True) if aid else None
        if not a:
            return jsonify({"ok": False, "message": "缺少 mute_id 或 id"}), 400
        import mon_alert
        keys = mon_alert.alert_mute_keys(a)
        rows = q("SELECT id FROM alert_mute WHERE canceled_at IS NULL AND mute_key IN (%s)"
                 % ",".join(["%s"] * len(keys)), tuple(keys))
        if not rows:
            return jsonify({"ok": False, "message": "该告警当前没有被屏蔽"})
        mid = rows[0]["id"]
    m = q("SELECT * FROM alert_mute WHERE id=%s", (mid,), one=True)
    if not m:
        return jsonify({"ok": False, "message": "屏蔽记录不存在"}), 404
    if not can_write(m["domain"]):
        return jsonify({"ok": False, "message": "403：需要「%s」的修改权限"
                        % PERM_CN.get(m["domain"], m["domain"])}), 403
    if m.get("canceled_at"):
        return jsonify({"ok": True, "message": "该屏蔽此前已取消"})
    u = current_user()
    ex("UPDATE alert_mute SET canceled_at=NOW(), canceled_by=%s WHERE id=%s",
       (u["username"], mid))
    _audit("alert_unmute", (m.get("dev_name") or m["mute_key"])[:120],
           "unmute %s by %s" % (m["mute_key"], u["username"]), True)
    cache_bump("device")
    return jsonify({"ok": True, "message": "已取消屏蔽，相关告警恢复推送机器人"})


# 「打开页面即检测实时内容」的心跳间隔（秒）；0 = 只检测一次
ARP_AUTO_CHECK_SECONDS = int(((FILE_CFG.get("traffic") or {}).get("arp_auto_check_seconds", 300)))
# 完整采集的最小间隔（秒）：ARP 表每分钟都在变，若「一检出变更就完整采集」，
# 页面开着时会把设备负载抬到原来的 4~5 倍 —— 不足这个间隔只提示、不采集。
ARP_REFRESH_MIN_SECONDS = int(((FILE_CFG.get("traffic") or {}).get("refresh_min_seconds", 600)))


# --------------------------------------------------------------------------
# ARP / 对外流量：预加载上次检测内容 + 打开页面就检测实时内容（2026-09-22）
#
# 流程：
#   ① 打开页面：秒出**上次检测**的内容（快照来自 Redis；过期/重启后回退到落盘快照）
#   ② 同时后台跑**轻量实时探测**（ARP 表 + 防火墙会话总览 + 出口速率，实测约 15 秒）
#   ③ 探测值与上次快照比对：
#        · 没变 → 只把 KPI 刷成实时值，状态条写「与上次检测一致」
#        · 变了 → 触发完整采集，采完后**局部加载**新的实时内容（不整页跳、不丢滚动）
# 为什么不全用完整采集：一次 100~160 秒（防火墙 3 万条会话明细 + 19 台交换机 MAC 表），
# 打开页面等不起；轻量探测十几秒就能判断「有没有变」。
# --------------------------------------------------------------------------
NETMAP_JS = r"""
/* 整网 3D 架构：☁ 云/互联网 → 🛡 出口安全 → 🧠 核心 → 🔀 汇聚/控制 → 🔌 接入 → 🖥 终端/业务
   六层立体排布 + 真实链路（交换机互测 / 终端接入定位 / 云纳管通道）+ 状态着色。
   数据由服务端 mon_netmap.build() 组装（只读库与缓存，页面秒开）。 */
(function () {
  var box = document.getElementById('c3d');
  if (!box) { return; }
  if (!window.THREE) {
    box.innerHTML = "<div class='muted' style='padding:24px'>3D 引擎未加载"
      + "（static/three.min.js 缺失），请检查部署包。</div>";
    return;
  }
  var D = window.NETMAP_DATA || {};
  var NODES = (D.nodes || []).slice();
  var LINKS = (D.links || []).slice();
  var LAYERS = D.layers || [];
  if (!NODES.length) {
    box.innerHTML = "<div class='muted' style='padding:24px'>暂无数据（设备台账为空或"
      + "数据库不可用）。可点上方「🔄 重新载入」。</div>";
    return;
  }

  /* ================= 基础场景 ================= */
  var W = function () { return box.clientWidth || 1000; };
  var H = function () { return Math.max(520, Math.min(880, window.innerHeight - 200)); };
  var scene = new THREE.Scene();
  scene.background = new THREE.Color(0x061529);
  scene.fog = new THREE.Fog(0x061529, 430, 1500);
  var camera = new THREE.PerspectiveCamera(44, W() / H(), 0.5, 2600);
  var renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setSize(W(), H());
  box.appendChild(renderer.domElement);
  var controls = new THREE.OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true; controls.dampingFactor = 0.08;
  controls.minDistance = 60; controls.maxDistance = 1200;
  controls.autoRotate = true; controls.autoRotateSpeed = 0.32;
  var HOME = { pos: new THREE.Vector3(30, 210, 470), tgt: new THREE.Vector3(0, 50, 0) };
  camera.position.copy(HOME.pos);
  controls.target.copy(HOME.tgt);
  scene.add(new THREE.HemisphereLight(0xa8dcff, 0x0a1a30, 0.98));
  var d1 = new THREE.DirectionalLight(0xffffff, 0.6); d1.position.set(90, 260, 140); scene.add(d1);
  var d2 = new THREE.DirectionalLight(0x39c6ff, 0.3); d2.position.set(-140, 70, -130); scene.add(d2);
  var ground = new THREE.Mesh(new THREE.PlaneGeometry(1200, 1200),
    new THREE.MeshBasicMaterial({ color: 0x071a31, transparent: true, opacity: 0.5 }));
  ground.rotation.x = -Math.PI / 2; ground.position.y = -40; scene.add(ground);

  /* ================= 颜色 / 工具 ================= */
  var NET_OK = 0x22c55e, NET_BAD = 0xff3b3b, NET_WARN = 0xffb648, NET_UNK = 0x8aa3c4;
  var LINK_UP = 0x2f9bff, LINK_DOWN = 0xff3b3b, LINK_UNK = 0x94a3b8;
  var LINK_CLOUD = 0x8b5cf6, LINK_ACC = 0x38bdf8, LINK_MGMT = 0xf472b6;
  function statusColor(s) {
    if (s === 'ok') { return NET_OK; }
    if (s === 'bad' || s === 'offline') { return NET_BAD; }
    if (s === 'warn') { return NET_WARN; }
    return NET_UNK;
  }
  function css(c) { return '#' + ('000000' + c.toString(16)).slice(-6); }
  function esc(x) {
    return String(x === null || x === undefined ? '' : x)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function mat(color, glow) {
    return new THREE.MeshStandardMaterial({
      color: color, metalness: 0.5, roughness: 0.36,
      emissive: new THREE.Color(color).multiplyScalar(glow === undefined ? 0.35 : glow) });
  }
  function dim(x, k) {                      // 变暗（未选中时压暗背景元素）
    var c = new THREE.Color(x);
    return c.multiplyScalar(k).getHex();
  }
  function label(text, color, scale) {
    var pad = 10, fs = 34;
    var cv = document.createElement('canvas'), ctx = cv.getContext('2d');
    var font = '600 ' + fs + 'px "Microsoft YaHei","PingFang SC",sans-serif';
    ctx.font = font;
    cv.width = Math.ceil(ctx.measureText(text).width) + pad * 2;
    cv.height = fs + pad * 2;
    ctx = cv.getContext('2d');
    ctx.font = font;
    ctx.fillStyle = 'rgba(6,21,41,.8)';
    ctx.strokeStyle = 'rgba(65,190,255,.55)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(pad, 1); ctx.lineTo(cv.width - pad, 1); ctx.lineTo(cv.width - pad, cv.height - 1);
    ctx.lineTo(pad, cv.height - 1); ctx.closePath();
    ctx.fill(); ctx.stroke();
    ctx.fillStyle = css(color);
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText(text, cv.width / 2, cv.height / 2 + 1);
    var tex = new THREE.CanvasTexture(cv);
    tex.minFilter = THREE.LinearFilter;
    var sp = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true,
      depthTest: false, depthWrite: false }));
    var k = scale || 1;
    sp.scale.set(4.2 * k * (cv.width / cv.height), 4.2 * k, 1);
    sp.renderOrder = 30;
    return sp;
  }
  function statusPillCn(s) {
    return ({ ok: '正常', bad: '异常', warn: '告警', offline: '离线', unknown: '未探测' })[s] || s;
  }

  /* ================= 层：平面 + 层名 ================= */
  var LY_Y = { cloud: 132, edge: 108, core: 82, dist: 54, access: 27, end: -8 };
  var PLANE_W = 300, PLANE_D = 330;
  var planes = {}, planeLabels = [];
  LAYERS.forEach(function (L, idx) {
    var y = LY_Y[L.id];
    if (y === undefined) { return; }
    var pg = new THREE.Mesh(new THREE.BoxGeometry(PLANE_W, 1.2, PLANE_D),
      new THREE.MeshBasicMaterial({ color: 0x0d2a4d, transparent: true, opacity: 0.34 }));
    pg.position.set(0, y - 13, 0);
    scene.add(pg);
    var edge = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.BoxGeometry(PLANE_W, 1.2, PLANE_D)),
      new THREE.LineBasicMaterial({ color: 0x2f6ea8, transparent: true, opacity: 0.5 }));
    edge.position.copy(pg.position);
    scene.add(edge);
    planes[L.id] = { pad: pg, edge: edge };
    var cnt = NODES.filter(function (n) { return n.layer === L.id; }).length;
    var bad = NODES.filter(function (n) {
      return n.layer === L.id && (n.status === 'bad' || n.status === 'offline'); }).length;
    var txt = L.icon + ' ' + L.name + '  ' + cnt + ' 项' + (bad ? ' · 异常 ' + bad : '');
    var lb = label(txt, bad ? 0xff7b85 : 0x9fd8ff, 0.95);
    lb.position.set(-PLANE_W / 2 + 34, y + 15, -PLANE_D / 2 + 8);
    scene.add(lb); planeLabels.push(lb);
    var ord = label('第 ' + (idx + 1) + ' 层', 0x5f8bb5, 0.62);
    ord.position.set(-PLANE_W / 2 + 16, y + 4, PLANE_D / 2 - 14);
    scene.add(ord); planeLabels.push(ord);
  });

  /* ================= 布局 ================= */
  var pos = {};                     // id -> Vector3
  var groupLabels = [];
  function packRows(list, perRow) {
    var rows = [], cur = [];
    for (var i = 0; i < list.length; i++) {
      cur.push(list[i]);
      if (cur.length >= perRow) { rows.push(cur); cur = []; }
    }
    if (cur.length) { rows.push(cur); }
    return rows;
  }
  function placeRows(items, y, z0, perRow, colGap, rowGap, tag) {
    var rows = packRows(items, perRow);
    var z = z0;
    rows.forEach(function (row, ri) {
      row.forEach(function (n, i) {
        pos[n.id] = new THREE.Vector3((i - (row.length - 1) / 2) * colGap, y, z);
      });
      if (tag && ri === 0) {
        var lb = label(tag, 0x7fb0dd, 0.72);
        // 行首左侧放组名（用该行最左节点再往左 2 个位）
        var left = Math.min.apply(null, row.map(function (n) { return pos[n.id].x; }));
        lb.position.set(left - 22, y + 11, z - 4);
        scene.add(lb); groupLabels.push(lb);
      }
      z += rowGap;
    });
    return z;
  }
  function byLayer(id) {
    return NODES.filter(function (n) { return n.layer === id; });
  }
  var nCloud = byLayer('cloud'), nEdge = byLayer('edge'), nCore = byLayer('core');
  var nDist = byLayer('dist'), nAcc = byLayer('access'), nEnd = byLayer('end');
  [nCloud, nDist].forEach(function (list, k) {
    placeRows(list, LY_Y[k === 0 ? 'cloud' : 'dist'], -30, 5, 30, 34);
  });
  placeRows(nEdge, LY_Y.edge, -20, 2, 34, 36);
  placeRows(nCore, LY_Y.core, -20, 2, 34, 36);
  placeRows(nAcc, LY_Y.access, -34, 5, 26, 30);
  // 终端层按「域」分带，从上往下：服务器 → 展厅大屏 → 管理面 → 聚合块
  (function layoutEnd() {
    var groups = [
      { tag: '🗄 服务器', items: nEnd.filter(function (n) { return n.domain === 'server'; }),
        per: 6, col: 24, row: 26 },
      { tag: '🖥 展厅大屏', items: nEnd.filter(function (n) { return n.domain === 'exhibition'; }),
        per: 7, col: 23, row: 24 },
      { tag: '🧑‍💻 管理面', items: nEnd.filter(function (n) { return n.kind === 'mgmt'; }),
        per: 4, col: 26, row: 26 },
      { tag: '📶 聚合（无线）', items: nEnd.filter(function (n) { return n.kind === 'cluster'; }),
        per: 3, col: 30, row: 28 }
    ];
    var total = 0, i;
    for (i = 0; i < groups.length; i++) {
      total += Math.max(1, Math.ceil(groups[i].items.length / groups[i].per)) * groups[i].row + 10;
    }
    var z = -total / 2;
    for (i = 0; i < groups.length; i++) {
      if (!groups[i].items.length) { continue; }
      z = placeRows(groups[i].items, LY_Y.end, z, groups[i].per, groups[i].col, groups[i].row,
        groups[i].tag);
      z += 10;
    }
  })();

  /* ================= 节点模型 ================= */
  var SCALE = { fw: 1.5, core: 1.75, ac: 1.25, dist: 1.1, access: 0.95, server: 1.0,
                screen: 0.62, acpanel: 0.5, mgmt: 0.95, cloud: 1.5, cluster: 1.25 };
  var meshOf = {}, matsOf = {}, ringOf = {}, labelOf = {}, pickables = [];
  function chassis(g, w, h, d, color, glow, y) {
    var m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat(color, glow));
    m.position.y = y || 0;
    g.add(m);
    matsOf[g.userData.id].push(m.material);
    return m;
  }
  function portRow(g, w, y, z, n, color) {
    for (var i = 0; i < n; i++) {
      var pm = new THREE.Mesh(new THREE.BoxGeometry(w * 0.55 / n, 0.16, 0.12),
        new THREE.MeshBasicMaterial({ color: color }));
      pm.position.set(-w * 0.24 + (i * w * 0.48) / Math.max(1, n - 1), y, z);
      g.add(pm);
    }
  }
  function makeNode(n) {
    var g = new THREE.Group();
    var s = SCALE[n.shape] || 1;
    var col = statusColor(n.status);
    g.userData = { kind: 'node', id: n.id, rec: n };
    matsOf[n.id] = [];
    var shape = n.shape;
    if (shape === 'cloud') {                                     // 三个球叠成云
      var cs = [[0, 0, 0, 2.6], [-2.2, -0.4, 0.5, 1.7], [2.2, -0.5, -0.4, 1.9],
                [0.4, 0.9, -1.2, 1.5]];
      cs.forEach(function (c) {
        var sp = new THREE.Mesh(new THREE.SphereGeometry(c[3] * s, 14, 12), mat(col, 0.45));
        sp.position.set(c[0] * s, c[1] * s, c[2] * s);
        g.add(sp); matsOf[n.id].push(sp.material);
      });
    } else if (shape === 'screen') {                             // 展厅大屏：薄屏 + 支架
      chassis(g, 3.1 * s, 1.9 * s, 0.22 * s, col, 0.5, 1.6 * s);
      chassis(g, 0.5 * s, 1.3 * s, 0.5 * s, 0x2b4a6b, 0.1, 0.5 * s);
      chassis(g, 1.8 * s, 0.2 * s, 1.0 * s, 0x2b4a6b, 0.1, 0.1);
    } else if (shape === 'server') {                             // 塔式机箱 + 槽位
      chassis(g, 2.0 * s, 5.0 * s, 2.6 * s, col, 0.35, 2.5 * s);
      for (var i = 0; i < 4; i++) {
        var sl = new THREE.Mesh(new THREE.BoxGeometry(1.6 * s, 0.18 * s, 0.16 * s),
          new THREE.MeshBasicMaterial({ color: 0x93c5fd }));
        sl.position.set(0, (0.8 + i * 1.0) * s, 1.35 * s);
        g.add(sl);
      }
    } else if (shape === 'cluster') {                            // 一叠小方块（代表多台）
      for (var k2 = 0; k2 < 4; k2++) {
        var cb = new THREE.Mesh(new THREE.BoxGeometry(3.4 * s, 0.9 * s, 3.4 * s),
          mat(k2 === 3 ? col : dim(col, 0.55), 0.3));
        cb.position.set((k2 % 2 ? 0.4 : -0.4) * s, (0.5 + k2 * 1.0) * s, (k2 % 2 ? -0.3 : 0.3) * s);
        g.add(cb); matsOf[n.id].push(cb.material);
      }
    } else if (shape === 'acpanel') {                            // acpanel 形状（历史域，保留渲染兼容）
      chassis(g, 2.2 * s, 1.2 * s, 0.7 * s, col, 0.4, 0.6 * s);
      var led = new THREE.Mesh(new THREE.SphereGeometry(0.18 * s, 8, 8),
        new THREE.MeshBasicMaterial({ color: 0xe2f4ff }));
      led.position.set(0.8 * s, 0.6 * s, 0.42 * s);
      g.add(led);
    } else if (shape === 'mgmt') {                               // 管理主机：机箱 + 小显示器
      chassis(g, 2.4 * s, 3.4 * s, 2.4 * s, col, 0.35, 1.7 * s);
      chassis(g, 2.2 * s, 1.4 * s, 0.2 * s, 0x8bd3ff, 0.6, 4.2 * s);
    } else {                                                     // 网络设备机箱
      var hh = shape === 'core' ? 2.6 * s : (shape === 'fw' ? 2.2 * s : 1.9 * s);
      var ww = shape === 'core' ? 8.4 * s : (shape === 'fw' ? 4.4 * s : 7.0 * s);
      chassis(g, ww, hh, 3.4 * s, col, 0.38, hh / 2);
      if (shape === 'core') {
        portRow(g, ww, 1.85 * s, 1.72 * s, 22, 0xbfe3ff);
        portRow(g, ww, 1.05 * s, 1.72 * s, 22, 0x8fd0ff);
      } else if (shape === 'fw') {
        var stripe = new THREE.Mesh(new THREE.BoxGeometry(ww, 0.5 * s, 3.5 * s),
          mat(0xff5c68, 0.6));                                        // 安全条（固定红，不随状态改色）
        stripe.position.y = hh + 0.3 * s;
        g.add(stripe);
        portRow(g, ww, 1.1 * s, 1.75 * s, 8, 0xffd0d6);
      } else if (shape === 'ac') {
        for (var a2 = -1; a2 <= 1; a2 += 2) {
          var ant = new THREE.Mesh(new THREE.CylinderGeometry(0.09 * s, 0.09 * s, 3.2 * s, 6),
            mat(0x2bf5b6, 0.5));
          ant.position.set(a2 * 2.0 * s, hh + 1.4 * s, -0.6 * s);
          ant.rotation.z = a2 * 0.22;
          g.add(ant); matsOf[n.id].push(ant.material);
        }
        portRow(g, ww, 1.0 * s, 1.75 * s, 12, 0xbfe3ff);
      } else if (shape === 'dist') {
        chassis(g, 2.6 * s, 0.9 * s, 3.0 * s, dim(col, 0.8), 0.5, hh + 0.5 * s);  // 上行模块
        portRow(g, ww, 1.0 * s, 1.75 * s, 16, 0xbfe3ff);
      } else {
        portRow(g, ww, 0.95 * s, 1.75 * s, 12, 0xbfe3ff);
      }
    }
    // 状态光环（底盘）
    var ringR = 5.2;
    if (shape === 'screen') { ringR = 2.5; }
    else if (shape === 'acpanel') { ringR = 2.1; }
    else if (shape === 'server') { ringR = 3.4; }
    else if (shape === 'cluster') { ringR = 4.6; }
    else if (shape === 'cloud') { ringR = 5.6; }
    else if (shape === 'fw') { ringR = 6.0; }
    var ring = new THREE.Mesh(new THREE.TorusGeometry(ringR * s, 0.16, 8, 30),
      mat(col, 0.95));
    ring.rotation.x = Math.PI / 2;
    ring.position.y = 0.1;
    g.add(ring);
    ringOf[n.id] = ring;
    matsOf[n.id].push(ring.material);

    var p = pos[n.id] || new THREE.Vector3();
    g.position.copy(p);
    var txt = n.kind === 'cluster' ? n.name
      : (['cloud', 'mgmt'].indexOf(n.kind) >= 0 ? n.name
        : (n.name.length > 16 ? n.name.slice(0, 15) + '…' : n.name));
    var lb = label(txt, col, n.shape === 'screen' || n.shape === 'acpanel' ? 0.5 : 0.62);
    lb.position.set(p.x, p.y + (shape === 'cloud' ? 8 : (shape === 'server' ? 7 : 6.4)), p.z);
    scene.add(lb);
    labelOf[n.id] = lb;
    g.traverse(function (o) { if (o.isMesh) { o.userData = g.userData; pickables.push(o); } });
    scene.add(g);
    meshOf[n.id] = g;
    return g;
  }
  NODES.forEach(makeNode);

  /* ================= 链路 ================= */
  var linkObjs = [];                 // {line, rec, kind}
  function curveBetween(a, b, lift) {
    var p1 = a.clone(), p2 = b.clone();
    var mid = p1.clone().lerp(p2, 0.5);
    mid.y += (lift === undefined ? 6 : lift);
    return new THREE.CatmullRomCurve3([p1, mid, p2]);
  }
  function drawLinks() {
    LINKS.forEach(function (l) {
      var pa = pos[l.a], pb = pos[l.b];
      if (!pa || !pb) { return; }
      var color = LINK_UP, op = 0.9, rad = 0.22, dash = false;
      if (l.kind === 'backbone') {
        if (l.state === 'down') { color = LINK_DOWN; rad = 0.3; }
        else if (l.state === 'unknown') { color = LINK_UNK; op = 0.5; rad = 0.16; }
      } else if (l.kind === 'access') {
        color = (l.state === 'up') ? LINK_ACC : (l.state === 'warn' ? NET_WARN : NET_BAD);
        op = l.inferred ? 0.34 : 0.6; rad = l.inferred ? 0.08 : 0.12; dash = !!l.inferred;
      } else if (l.kind === 'cloud') {
        color = LINK_CLOUD; op = 0.42; rad = 0.13;
      } else {
        color = LINK_MGMT; op = 0.4; rad = 0.1; dash = true;
      }
      var lift = l.kind === 'backbone' ? 4 : (l.kind === 'cloud' ? 10 : 2);
      var obj;
      if (dash) {
        var geo = new THREE.BufferGeometry().setFromPoints([pa.clone(), pb.clone()]);
        obj = new THREE.Line(geo, new THREE.LineDashedMaterial({
          color: color, transparent: true, opacity: op, dashSize: 2.4, gapSize: 1.8 }));
        obj.computeLineDistances();
        scene.add(obj);
      } else {
        obj = new THREE.Mesh(new THREE.TubeGeometry(curveBetween(pa, pb, lift), 16, rad, 8, false),
          mat(color, 0.6));
        obj.material.transparent = true;
        obj.material.opacity = op;
        scene.add(obj);
      }
      linkObjs.push({ obj: obj, rec: l, kind: l.kind });
    });
  }
  drawLinks();

  /* ================= 视图（图例开关 + 域/层筛选） ================= */
  var VIEW = { hidden: {}, doms: [], layer: '', sts: [] };
  var labOn = true;                       // 必须在这里就绪：applyView 会读它
  var nodeById = {};
  NODES.forEach(function (n) { nodeById[n.id] = n; });
  var DOM_KEYS = ['switch', 'exhibition', 'server', 'cloud', 'mgmt'];
  function domOf(n) {
    if (n.kind === 'cloud') { return 'cloud'; }
    if (n.kind === 'mgmt') { return 'mgmt'; }
    if (n.kind === 'cluster') { return n.domain === 'ac' ? 'ac' : 'switch'; }
    return n.domain;
  }
  function effVisible(o) {
    var q = o;
    while (q) { if (q.visible === false) { return false; } q = q.parent; }
    return true;
  }
  function applyView(fit) {
    var anyDom = VIEW.doms.length > 0;
    NODES.forEach(function (n) {
      var g = meshOf[n.id];
      if (!g) { return; }
      var d = domOf(n);
      var on = true;
      if (anyDom && VIEW.doms.indexOf(d) < 0) { on = false; }
      if (VIEW.layer && n.layer !== VIEW.layer) { on = false; }
      if (VIEW.sts.length && !stHit(n.status)) { on = false; }
      g.visible = on;
      if (labelOf[n.id]) { labelOf[n.id].visible = on && labOn; }
    });
    linkObjs.forEach(function (o) {
      var l = o.rec, keep = true;
      var na = nodeById[l.a], nb = nodeById[l.b];
      if (VIEW.hidden[l.kind === 'backbone' ? 'bb' : (l.kind === 'access' ? 'acc'
        : (l.kind === 'cloud' ? 'cloud' : 'mgmt'))]) { keep = false; }
      if (anyDom) {
        if (!na || !nb) { keep = false; }
        else if (VIEW.doms.indexOf(domOf(na)) < 0 && VIEW.doms.indexOf(domOf(nb)) < 0) { keep = false; }
      }
      if (VIEW.layer && (!na || !nb || (na.layer !== VIEW.layer && nb.layer !== VIEW.layer))) {
        keep = false;
      }
      if (keep && VIEW.sts.length) {
        /* 状态筛选：两端都不在选中状态里就收起这条链路 */
        if (!na || !nb || (!stHit(na.status) && !stHit(nb.status))) { keep = false; }
      }
      o.obj.visible = keep;
    });
    Object.keys(planes).forEach(function (k) {
      var p = planes[k];
      p.pad.visible = !VIEW.hidden.plane;
      p.edge.visible = !VIEW.hidden.plane;
    });
    planeLabels.concat(groupLabels).forEach(function (l) {
      l.visible = labOn && !VIEW.hidden.plane;
    });
    if (fit !== false) { /* 保持视角 */ }
  }
  /* ================= 交互：悬停 / 选中 ================= */
  var ray = new THREE.Raycaster(), mouse = new THREE.Vector2(-9, -9), hovered = null, selected = null;
  var tip = document.getElementById('tip3d'), panel = document.getElementById('info3d');
  function atMouse(e) {
    var r = renderer.domElement.getBoundingClientRect();
    mouse.x = ((e.clientX - r.left) / r.width) * 2 - 1;
    mouse.y = -((e.clientY - r.top) / r.height) * 2 + 1;
  }
  function hitNode() {
    ray.setFromCamera(mouse, camera);
    var list = pickables.filter(effVisible);
    var hits = ray.intersectObjects(list, false);
    if (!hits.length) { return null; }
    return hits[0].object.userData.id;
  }
  function focusNode(id) {
    var g = meshOf[id];
    if (!g) { return; }
    var p = g.position;
    var out = new THREE.Vector3(p.x, 0, p.z);
    if (out.length() < 0.01) { out.set(0, 0, 1); }
    out.normalize().multiplyScalar(70);
    camera.position.set(p.x + out.x, p.y + 42, p.z + out.z);
    controls.target.set(p.x, p.y, p.z);
    controls.update();
  }
  function linkRows(id) {
    var out = [];
    LINKS.forEach(function (l) {
      var me = null, other = null;
      if (l.a === id) { me = l.a_port; other = nodeById[l.b]; }
      else if (l.b === id) { me = l.b_port; other = nodeById[l.a]; }
      else { return; }
      if (!other) { return; }
      var dir = '';
      if (l.kind === 'backbone') {
        var ly = (nodeById[l.a] || {}).layer, ly2 = (nodeById[l.b] || {}).layer;
        var ia = LAYERS.map(function (x) { return x.id; }).indexOf(ly);
        var ib = LAYERS.map(function (x) { return x.id; }).indexOf(ly2);
        var mine = (l.a === id) ? ia : ib;
        var otherI = (l.a === id) ? ib : ia;
        dir = otherI < mine ? '↑ 上联' : (otherI > mine ? '↓ 下联' : '↔ 平级');
      } else if (l.kind === 'access') { dir = (l.b === id) ? '↑ 上联（本终端接入口）' : '↓ 下联终端'; }
      else if (l.kind === 'cloud') { dir = '☁ 云 / 出口通道'; }
      else { dir = '🧑‍💻 管理通道'; }
      var a2b = (l.a === id) ? l.a2b_ms : l.b2a_ms;
      var b2a = (l.a === id) ? l.b2a_ms : l.a2b_ms;
      out.push({ dir: dir, name: other.name + (other.sub ? '（' + other.sub + '）' : ''),
                 myPort: me || '', opPort: l.a === id ? l.b_port : l.a_port,
                 state: l.state, ms: a2b, ms2: b2a, kind: l.kind,
                 label: l.label || '', inferred: !!l.inferred });
    });
    return out;
  }
  function showPanel(n) {
    if (!panel) { return; }
    if (!n) { panel.classList.remove('open'); panel.innerHTML = ''; return; }
    var col = css(statusColor(n.status));
    var rows = Object.keys(n.meta || {}).map(function (k) {
      var v = n.meta[k];
      if (v === null || v === undefined || v === '') { return ''; }
      return '<div class="muted" style="font-size:12.5px"><b style="color:#9db8d9">'
        + esc(k) + '</b>：' + esc(v) + '</div>';
    }).join('');
    var lks = linkRows(n.id).map(function (l) {
      var st = l.state === 'down' ? '<span class="pill bad">不通</span>'
        : (l.state === 'unknown' ? '<span class="pill unk">未测</span>'
          : '<span class="pill ok">通</span>');
      var ms = (l.ms === null || l.ms === undefined) ? '-' : (l.ms + ' ms');
      return '<div class="peer"><b>' + esc(l.dir) + '</b> ' + esc(l.name) + ' ' + st
        + (l.inferred ? ' <span class="pill unk">推断</span>' : '')
        + '<div class="muted mono" style="font-size:11.5px">本端 '
        + esc(l.myPort || '-') + ' → 对端 ' + esc(l.opPort || '-')
        + (l.kind === 'backbone' ? ' · 本端 ping 对端 ' + ms : '')
        + (l.label ? ' · ' + esc(l.label) : '') + '</div></div>';
    }).join('') || '<div class="muted" style="font-size:12px">无直连链路</div>';

    /* ---- 告警 / 异常节点：展示关联告警台账的详细内容 ----
       触发条件放宽为「节点告警态」或「挂着未结束的告警台账」：
       acked 的节点在拓扑上按 ok 显示（绿色），但台账里仍有已确认记录，
       点开也应能看到详情并跳转到告警中心做取消确认等后续操作。 */
    var isAlarm = (n.status === 'warn' || n.status === 'bad' || n.status === 'offline');
    var als = n.alerts || [];
    var hasAlerts = als.length > 0;
    var alertsHtml = '';
    if (hasAlerts) {
      var nFire = als.filter(function (a) { return a.status === 'firing'; }).length;
      var nAck = als.length - nFire;
      var sum = (nFire ? nFire + ' 条未恢复' : '')
        + (nFire && nAck ? ' / ' : '') + (nAck ? nAck + ' 条已确认' : '');
      alertsHtml = '<div class="sub" style="margin-top:9px;color:#ffb648">'
        + '🔔 关联告警（' + sum + '）</div>'
        + als.map(function (a) {
            var lvCls = (a.level === 'critical') ? 'bad'
              : ((a.level === 'warn' || a.level === 'warning') ? 'warn' : 'unk');
            var stTag = (a.status === 'acked')
              ? '<span class="pill acked">👌 已确认 ' + esc((a.acked_by || '') + ' ' + (a.acked_at || '')) + '</span>'
              : '<span class="pill bad">未恢复</span>';
            return '<div class="peer" style="border-left:2px solid '
              + ((a.level === 'critical') ? '#ff3b3b' : '#ffb648') + ';padding-left:8px;margin:6px 0">'
              + '<span class="pill ' + lvCls + '">' + esc(a.level === 'warning' ? '预警' : (a.level === 'critical' ? '严重' : esc(a.level)))
              + '</span> ' + stTag
              + '<div style="font-size:12.5px;margin-top:4px">' + esc(a.title) + '</div>'
              + (a.detail ? '<div class="muted" style="font-size:11.5px;margin-top:3px;white-space:pre-wrap">'
                  + esc(a.detail) + '</div>' : '')
              + '<div class="muted mono" style="font-size:11px;margin-top:4px">'
              + '开始 ' + esc(a.started_at) + ' · 类别 ' + esc(a.kind)
              + (a.pushed ? (a.push_ok ? ' · 已推送机器人' : ' · 推送失败') : ' · 待推送')
              + '</div></div>';
          }).join('');
    } else if (isAlarm) {
      /* 采集链路/连通性等「节点健康度」异常，未必在告警台账里 */
      alertsHtml = '<div class="sub" style="margin-top:9px;color:#ffb648">🔔 状态说明</div>'
        + '<div class="muted" style="font-size:12.5px;line-height:1.6">'
        + '该节点当前为「' + esc(statusPillCn(n.status))
        + '」。此类异常由节点健康度探测产生（如采集滞后 / 链路不通），'
        + '未进入告警台账。请点下方「告警中心」查看是否有相关记录。</div>';
    }

    var acts = [];
    if (n.did) {
      acts.push('<a class="btn-sm" href="/device/' + n.did + '">🔎 设备详情</a>');
      if (n.kind === 'switch' && n.shape !== 'fw') {
        acts.push('<a class="btn-sm" href="/switch/' + n.did + '">🔌 3D 端口面板</a>');
      }
    }
    /* 告警/异常/已确认节点：直达告警中心做确认 / 取消确认 / 屏蔽 / 批量处理 */
    if (isAlarm || hasAlerts) {
      var alHref = n.did ? ('/alerts?device=' + encodeURIComponent(n.did))
                         : ('/alerts?q=' + encodeURIComponent(n.ip || n.name || ''));
      acts.unshift('<a class="btn-sm btn-ok" href="' + alHref
        + '" style="background:rgba(255,180,72,.16);border-color:#ffb648">'
        + '🚨 在告警中心处理</a>');
    }
    if (n.kind === 'switch') { acts.push('<a class="btn-sm" href="/topo">🧭 交换机 3D 拓扑</a>'); }
    acts.push('<a class="btn-sm" href="/vlan">🧩 VLAN 关系图</a>');
    var ex = '';
    if (n.expand && n.expand.length) {
      ex = '<div class="sub">成员（前 ' + n.expand.length + ' 个）</div>'
        + n.expand.slice(0, 14).map(function (m) {
          return '<div class="muted" style="font-size:12px">'
            + '<span class="pill ' + (m.status === 'ok' ? 'ok' : (m.status === 'warn' ? 'warn' : 'bad'))
            + '">' + esc(statusPillCn(m.status)) + '</span> ' + esc(m.name)
            + (m.location ? ' <span style="opacity:.7">' + esc(m.location) + '</span>' : '')
            + '</div>';
        }).join('');
    }
    panel.innerHTML = '<div class="hd"><b>' + esc(n.name) + '</b>'
      + '<span class="pill ' + (n.status === 'ok' ? 'ok' : (n.status === 'warn' ? 'warn'
          : (n.status === 'unknown' ? 'unk' : 'bad'))) + '">'
      + esc(statusPillCn(n.status)) + '</span>'
      + '<span class="x" id="nmclose">✕</span></div>'
      + '<div class="muted mono" style="font-size:12px">' + esc(n.ip || '—') + ' · '
      + esc(LAYERS.map(function (x) { return x.id === n.layer ? x.icon + x.name : ''; })
        .join('')) + '</div>'
      + '<div style="margin:6px 0 4px;color:' + col + ';font-size:12.5px">'
      + esc(n.status_text || '') + '</div>'
      + rows
      + alertsHtml
      + '<div class="sub">直连链路（' + linkRows(n.id).length + '）</div>' + lks + ex
      + '<div style="margin-top:10px;display:flex;gap:6px;flex-wrap:wrap">'
      + acts.join('') + '<a class="btn-sm" href="#" id="nmfit">🎯 定位</a></div>';
    panel.classList.add('open');
    var cl = document.getElementById('nmclose');
    if (cl) { cl.onclick = function () { select(null); }; }
    var ft = document.getElementById('nmfit');
    if (ft) { ft.onclick = function (ev) { ev.preventDefault(); focusNode(n.id); }; }
  }
  function select(id) {
    selected = id || null;
    NODES.forEach(function (n) {
      var g = meshOf[n.id];
      if (!g) { return; }
      var on = (!selected || n.id === selected);
      g.scale.setScalar(on ? (n.id === selected ? 1.35 : 1) : 0.82);
    });
    showPanel(selected ? nodeById[selected] : null);
  }
  renderer.domElement.addEventListener('mousemove', function (e) {
    atMouse(e);
    var id = hitNode();
    if (id !== hovered) {
      hovered = id;
      if (tip) {
        if (id) {
          var n = nodeById[id];
          tip.innerHTML = '<b>' + esc(n.name) + '</b>'
            + '<div class="muted">' + esc(n.ip || LAYERS.map(function (x) {
              return x.id === n.layer ? x.name : ''; }).join('')) + ' · '
            + esc(statusPillCn(n.status)) + '</div>'
            + '<div class="muted" style="font-size:11.5px">'
            + esc((n.status_text || '').slice(0, 60)) + '</div>'
            + '<div style="font-size:11px;color:#7fd0ff;margin-top:5px">🖱 点击查看完整详情'
            + (n.alerts && n.alerts.length ? ' / 关联告警' : '') + '</div>';
          tip.style.display = 'block';
        } else { tip.style.display = 'none'; }
      }
      renderer.domElement.style.cursor = id ? 'pointer' : 'default';
    }
    if (tip && tip.style.display === 'block') {
      var r0 = box.getBoundingClientRect();
      tip.style.left = (e.clientX - r0.left + 14) + 'px';
      tip.style.top = (e.clientY - r0.top + 12) + 'px';
    }
  });
  renderer.domElement.addEventListener('mouseleave', function () {
    hovered = null; if (tip) { tip.style.display = 'none'; }
  });
  renderer.domElement.addEventListener('click', function (e) {
    atMouse(e);
    select(hitNode());
  });

  /* ================= 图例 / 工具条 ================= */
  var labOn = true;
  Array.prototype.forEach.call(document.querySelectorAll('.lg[data-k]'), function (el) {
    el.classList.add('tog');
    el.onclick = function () {
      var k = el.getAttribute('data-k');
      VIEW.hidden[k] = !VIEW.hidden[k];
      el.classList.toggle('off', !!VIEW.hidden[k]);
      applyView();
    };
  });
  /* 状态图例（正常 / 告警 / 异常·离线 / 未探测）：点一下只看这些状态的节点 */
  function stHit(s) {
    /* 「异常 / 离线」合并成一项：bad 与 offline 都算命中 */
    var k = (s === 'offline') ? 'bad' : s;
    return VIEW.sts.indexOf(k) >= 0;
  }
  Array.prototype.forEach.call(document.querySelectorAll('.lg[data-st]'), function (el) {
    el.classList.add('tog');
    el.onclick = function () {
      var s = el.getAttribute('data-st');
      var i = VIEW.sts.indexOf(s);
      if (i >= 0) { VIEW.sts.splice(i, 1); } else { VIEW.sts.push(s); }
      el.classList.toggle('on', i < 0);
      applyView();
    };
  });
  Array.prototype.forEach.call(document.querySelectorAll('.nmchip[data-d]'), function (el) {
    el.onclick = function () {
      var d = el.getAttribute('data-d');
      var i = VIEW.doms.indexOf(d);
      if (i >= 0) { VIEW.doms.splice(i, 1); } else { VIEW.doms.push(d); }
      el.classList.toggle('on', i < 0);
      applyView();
    };
  });
  var selLayer = document.getElementById('selnmlayer');
  if (selLayer) {
    selLayer.onchange = function () { VIEW.layer = selLayer.value; applyView(); };
  }
  var btnRot = document.getElementById('btnrot');
  function syncRot() { if (btnRot) { btnRot.textContent = controls.autoRotate ? '⏸ 停止旋转' : '▶ 自动旋转'; } }
  if (btnRot) {
    btnRot.onclick = function () { controls.autoRotate = !controls.autoRotate; syncRot(); };
  }
  syncRot();
  var btnReset = document.getElementById('btnreset');
  if (btnReset) {
    btnReset.onclick = function () {
      camera.position.copy(HOME.pos); controls.target.copy(HOME.tgt);
      VIEW.doms = []; VIEW.layer = ''; VIEW.hidden = {}; VIEW.sts = [];
      Array.prototype.forEach.call(document.querySelectorAll('.nmchip[data-d]'), function (el) {
        el.classList.remove('on');
      });
      Array.prototype.forEach.call(document.querySelectorAll('.lg[data-k]'), function (el) {
        el.classList.remove('off');
      });
      Array.prototype.forEach.call(document.querySelectorAll('.lg[data-st]'), function (el) {
        el.classList.remove('on');
      });
      if (selLayer) { selLayer.value = ''; }
      labOn = true;
      var bl = document.getElementById('btnlab');
      if (bl) { bl.textContent = '🏷 隐藏标签'; }
      select(null); applyView(); controls.update();
    };
  }
  applyView();                            // 初始：按默认（全部显示）铺一次
  var btnLab = document.getElementById('btnlab');
  if (btnLab) {
    btnLab.onclick = function () {
      labOn = !labOn;
      btnLab.textContent = labOn ? '🏷 隐藏标签' : '🏷 显示标签';
      applyView();
    };
  }
  var inp = document.getElementById('nminput');
  if (inp) {
    inp.onkeydown = function (e) { if (e.key === 'Enter') { findNode(); } };
  }
  var btnFind = document.getElementById('nmfind');
  if (btnFind) { btnFind.onclick = findNode; }
  function findNode() {
    if (!inp) { return; }
    var q = (inp.value || '').trim().toLowerCase();
    if (!q) { return; }
    var hit = null;
    NODES.forEach(function (n) {
      if (hit) { return; }
      if ((n.name || '').toLowerCase().indexOf(q) >= 0
        || (n.ip || '').toLowerCase().indexOf(q) >= 0
        || (n.role || '').toLowerCase().indexOf(q) >= 0) { hit = n; }
    });
    if (!hit) {
      if (panel) {
        panel.innerHTML = "<div class='muted' style='padding:10px'>没找到匹配「"
          + esc(q) + "」的设备</div>";
        panel.classList.add('open');
      }
      return;
    }
    VIEW.doms = []; VIEW.layer = '';
    Array.prototype.forEach.call(document.querySelectorAll('.nmchip[data-d]'),
      function (el) { el.classList.remove('on'); });
    if (selLayer) { selLayer.value = ''; }
    applyView();
    select(hit.id);
    focusNode(hit.id);
    controls.autoRotate = false; syncRot();
  }

  /* ================= 状态刷新（60 秒，只更颜色与统计，不重建场景） ================= */
  function setStatus(id, st) {
    var rec = nodeById[id];
    if (!rec) { return; }
    rec.status = st;
    var col = statusColor(st);
    (matsOf[id] || []).forEach(function (m) { m.color.setHex(col); });
    if (labelOf[id] && labelOf[id].material) { /* 标签颜色保持，避免闪烁 */ }
    if (ringOf[id]) { ringOf[id].material.color.setHex(col); }
  }
  function paintStats(s) {
    var el = document.getElementById('nmstat');
    if (!el || !s) { return; }
    var seg = [];
    seg.push("<span class='muted'>节点 <b>" + s.nodes + "</b> ｜ 链路 <b>" + s.links + "</b>");
    if (s.backbone) {
      seg.push("｜ 骨干 <b style='color:#2f9bff'>通 " + s.backbone.up + "</b>/"
        + s.backbone.total);
      if (s.backbone.down) {
        seg.push("<b style='color:#ff3b3b'>不通 " + s.backbone.down + "</b>");
      }
      if (s.backbone.unknown) { seg.push("未测 " + s.backbone.unknown); }
    }
    if (s.access_total) {
      seg.push("｜ 接入定位 <b>" + s.access_located + "</b>/" + s.access_total);
    }
    /* 「未恢复告警」与告警中心 /alerts 同源；黄色节点数改叫「告警节点」， */
    /* 数字口径不再混用（后端 _nm_stats_html 与此处必须保持一致）。 */
    seg.push("｜ <a href='/alerts' style='color:#ff8c8c;text-decoration:none'>未恢复告警 <b>"
      + (s.active_alerts || 0) + "</b></a>");
    if (s.abnormal) { seg.push("｜ <b style='color:#ff3b3b'>异常节点 " + s.abnormal + "</b>"); }
    if (s.warn) { seg.push("｜ <b style='color:#ffb648'>告警节点 " + s.warn + "</b>"); }
    seg.push("｜ 更新于 " + esc((s.generated_at || '').slice(11)) + "</span>");
    el.innerHTML = seg.join(" ");
    /* 顺带刷新状态图例上的数量（与统计条同源，避免图例数字停在开页那一刻） */
    var cnt = { ok: s.ok || 0, warn: s.warn || 0, bad: s.abnormal || 0,
                unknown: s.unknown || 0 };
    Object.keys(cnt).forEach(function (k) {
      var b = document.getElementById('nmcnt-' + k);
      if (b) { b.textContent = cnt[k]; }
    });
  }
  var lastIds = NODES.map(function (n) { return n.id; }).sort().join(',');
  setInterval(function () {
    fetch('/api/netmap', { cache: 'no-store' }).then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) { return; }
        paintStats(j.stats);
        var ids = (j.nodes || []).map(function (n) { return n.id; }).sort().join(',');
        if (ids !== lastIds) {
          var el = document.getElementById('nmstat');
          if (el) {
            el.innerHTML += " <a href='#' id='nmreload' style='color:#7fd0ff'>"
              + "结构有变化 → 点此重建 3D 场景</a>";
            var rl = document.getElementById('nmreload');
            if (rl) { rl.onclick = function (ev) { ev.preventDefault(); location.reload(); }; }
          }
          return;
        }
        (j.nodes || []).forEach(function (n) {
          setStatus(n.id, n.status);
          /* 告警明细同步到节点数据：面板正开着且选中的是该节点时即时重绘，
             否则下次点击时也会拿到最新告警（标题/确认状态/新增告警）。 */
          var rec = nodeById[n.id];
          if (rec) {
            rec.status_text = n.status_text;
            rec.alerts = n.alerts || [];
            if (selected === n.id && panel && panel.classList.contains('open')) {
              showPanel(rec);
            }
          }
        });
      })
      .catch(function () {});
  }, 60000);

  /* ================= 循环 ================= */
  function onResize() {
    camera.aspect = W() / H();
    camera.updateProjectionMatrix();
    renderer.setSize(W(), H());
  }
  window.addEventListener('resize', onResize);
  (function animate() {
    requestAnimationFrame(animate);
    controls.update();
    renderer.render(scene, camera);
  })();
  paintStats(D.stats || {});
  /* 排障与自动化测试用的钩子：可以按 id 选中设备、查可见节点数、手动跑一次
     「静默刷新」的着色逻辑（不用真的等 60 秒）。 */
  window.NETMAP_DEBUG = {
    nodes: NODES,
    ids: NODES.map(function (n) { return n.id; }),
    select: function (id) { select(id); },
    focus: function (id) { focusNode(id); },
    visibleCount: function () {
      return NODES.filter(function (n) {
        return meshOf[n.id] && meshOf[n.id].visible; }).length;
    },
    linkVisible: function () { return linkObjs.filter(function (o) { return o.obj.visible; }).length; },
    camera: function () { return camera.position.toArray(); },
    refreshWith: function (st) { setStatus(st.id, st.status); },
    paint: function (s) { paintStats(s || D.stats); }
  };
})();
"""


# --------------------------------------------------------------------------
# 整网 3D 架构（/netmap）：☁ 云/互联网 → 🛡 出口安全 → 🧠 核心 → 🔀 汇聚/控制
#                        → 🔌 接入 → 🖥 终端/业务
#
# 和另外两张图的关系：/topo 只看交换机的物理位置与互连；/vlan 只看 VLAN 三层关系；
# 这一页把**四个域**（交换机 / 展厅大屏 / 服务器）放进同一张分层立体图，
# 链路全是真数据：
#   · 交换机之间   → topo_link（LLDP 实测 + 定时双向互测）
#   · 终端到接入口 → endpoint_access（交换机 MAC 表实测；没定位到则按域推断并标注）
#   · 云/管理通道  → 出口 WAN 利用率、示例云纳管、钉钉推送、VNC 巡检
# 数据全部读库与缓存（毫秒级）→ 页面秒开；每 60 秒静默拉一次 /api/netmap，
# 只刷新颜色与统计，**不重建场景**（视角不会被 reset）。
# --------------------------------------------------------------------------
NETMAP_CHIPS = (("switch", "🔀 交换机"), ("exhibition", "🖥 展厅大屏"),
                ("server", "🗄 服务器"),
                ("cloud", "☁ 云/出口"), ("mgmt", "🧑‍💻 管理面"))


def _nm_stats_html(st) -> str:
    """统计条（用列表拼接，避免 %-format 参数对不上）。"""
    st = st or {}
    # ⚠ id 必须是 nmstat：前端 60 秒静默刷新就是靠 paintStats 往里写（漏了它统计条就不刷新）
    segs = ["<span class='muted' id='nmstat'>节点 <b>%s</b> ｜ 链路 <b>%s</b>"
            % (st.get("nodes", 0), st.get("links", 0))]
    bb = st.get("backbone") or {}
    if bb:
        segs.append("｜ 骨干 <b style='color:#2f9bff'>通 %s</b>/%s" % (bb.get("up", 0),
                                                                     bb.get("total", 0)))
        if bb.get("down"):
            segs.append("<b style='color:#ff3b3b'>不通 %s</b>" % bb["down"])
        if bb.get("unknown"):
            segs.append("未测 %s" % bb["unknown"])
    if st.get("access_total"):
        segs.append("｜ 接入定位 <b>%s</b>/%s" % (st.get("access_located", 0),
                                                 st.get("access_total", 0)))
    # 「未恢复告警」与告警中心 /alerts 的统计卡同源（alert_event firing 条数），
    # 点击直达告警中心。节点健康度另用「异常节点 / 告警节点」明确区分，
    # 避免把「采集链路滞后」这类黄色节点误读成一条告警台账记录。
    segs.append("｜ <a href='/alerts' style='color:#ff8c8c;text-decoration:none'>"
                "未恢复告警 <b>%s</b></a>" % int(st.get("active_alerts") or 0))
    if st.get("abnormal"):
        segs.append("｜ <b style='color:#ff3b3b'>异常节点 %s</b>" % st["abnormal"])
    if st.get("warn"):
        segs.append("｜ <b style='color:#ffb648'>告警节点 %s</b>" % st["warn"])
    if st.get("cache_ts"):
        segs.append("｜ 出口/无线数据 %s" % _e(str(st["cache_ts"])[11:]))
    segs.append("</span>")
    return "".join(segs)


def _nm_channel_html(st) -> str:
    """纳管通道健康度（每条的「最近运行 + 近 2 天错误数」）。"""
    ch = (st or {}).get("channels") or {}
    if not ch:
        return ""
    items = []
    for k, v in ch.items():
        age = v.get("age_s")
        if age is None:
            color, dot = "#8aa3c4", "⚪"
        elif age <= 900:
            color, dot = "#2bf5b6", "🟢"
        else:
            color, dot = "#ffb648", "🟡"
        items.append("<span class='nmch'><i style='background:%s'></i>%s %s"
                     "<span class='muted'> %s</span></span>"
                     % (color, dot, _e(v.get("cn") or k),
                        _e((v.get("last") or "无记录")[11:] or "无记录")))
    return ("<div class='nmchans'>纳管通道：" + "".join(items)
            + "<span class='muted'>（通道健康按最近一次运行判断，每 60 秒随页面刷新）</span></div>")


@app.route("/netmap")
@login_required
def netmap_view():
    """整网 3D 架构（六层立体 + 真实链路 + 状态着色）。"""
    if not (is_admin() or user_perms()):
        flash("该页面需要至少一个监控模块的只读权限")
        return redirect(url_for("home"))
    doms = [d for d in ("exhibition", "server") if can_read(d)]
    # 告警数按告警中心的口径（DOMAIN_CN 全部可读域）取，保证两页数字一致
    alert_doms = [d for d in DOMAIN_CN if can_read(d)]
    payload = mon_netmap.build(doms, alert_doms=alert_doms)
    st = payload.get("stats") or {}
    dj = json.dumps(payload, ensure_ascii=True).replace("</", "<\\/")
    layers = payload.get("layers") or []
    opts = "".join("<option value='%s'>%s %s</option>" % (_e(L["id"]), L["icon"], _e(L["name"]))
                   for L in layers)
    chips = "".join("<span class='nmchip' data-d='%s'>%s</span>" % (k, _e(v))
                    for k, v in NETMAP_CHIPS if k != "switch" or can_read("switch"))
    ctrl = ("<div class='topobar'>"
            "<button class='tb ghost' type='button' id='btnrot'>⏸ 停止旋转</button>"
            "<button class='tb ghost' type='button' id='btnreset'>🎯 重置视角</button>"
            "<button class='tb ghost' type='button' id='btnlab'>🏷 隐藏标签</button>"
            "<label class='muted'>只看层 <select id='selnmlayer'><option value=''>全部</option>"
            + opts + "</select></label>"
            "<span class='nmchips'>" + chips + "</span>"
            "<input id='nminput' class='nmin' placeholder='搜设备名 / IP / 角色'>"
            "<button class='tb ghost' type='button' id='nmfind'>🔍 定位</button>"
            "<a class='btn-sm' href='/netmap'>↻ 重新载入</a>"
            + _nm_stats_html(st) + "</div>")
    lg1 = "".join("<span class='lg' data-k='%s'><i style='background:%s'></i>%s</span>"
                  % (k, c, n) for k, n, c in (
                      ("bb", "━ 交换机互测链路", "#2f9bff"),
                      ("acc", "━ 终端接入链路", "#38bdf8"),
                      ("cloud", "━ 云 / 出口通道", "#8b5cf6"),
                      ("mgmt", "─ 管理通道（VNC）", "#f472b6"),
                      ("plane", "▦ 层平面", "#2f6ea8")))
    # 状态图例：可点（data-st）→ 3D 图只显示该状态的节点；数字由 paintStats 每 60s 刷新
    # 这里统计的是「节点数」，不是告警台账条数，文案必须写清楚，
    # 否则会被误读成「整网架构有 N 条告警」而和 /alerts 对不上。
    # 参数顺序：data-st(k) / 颜色(c) / 文字(n) / 计数 id(k) / 数量
    lg2 = "".join("<span class='lg stf' data-st='%s' title='点击只显示该状态的节点（可多选，再点取消）'>"
                  "<i style='background:%s'></i>%s <b id='nmcnt-%s'>%s</b></span>"
                  % (k, c, n, k, st.get(ck, 0))
                  for k, n, c, ck in (("ok", "🟢 正常节点", "#22c55e", "ok"),
                                      ("warn", "🟡 告警节点", "#ffb648", "warn"),
                                      ("bad", "🔴 异常/离线节点", "#ff3b3b", "abnormal"),
                                      ("unknown", "⚪ 未探测节点", "#8aa3c4", "unknown")))
    lg2 += ("<span class='lg'><i style='background:%s'></i>%s</span>"
            % ("#64748b", "╌ 虚线=推断（未在 MAC 表定位到）"))
    note = ("<div class='hintbox'>🧭 <b>六层立体架构</b>："
            "☁ 云/互联网 → 🛡 出口安全 → 🧠 核心 → 🔀 汇聚/控制 → 🔌 接入 → 🖥 终端/业务。<br>"
            "🖱 <b>左键拖动</b>旋转 · <b>滚轮</b>缩放 · <b>右键拖动</b>平移 · "
            "<b>悬停</b>看状态 · <b>点设备</b>看详情与直连链路（本端/对端端口、互测时延）。<br>"
            "🎛 <b>图例可点</b>开关图层；<b>域标签</b>可多选（只看交换机/展厅/服务器/云）；"
            "<b>状态图例（正常 / 告警 / 异常·离线 / 未探测）也可点</b>——点了 3D 图只留对应状态"
            "的设备（可多选，再点一次取消，配合「🎯 重置视角」恢复）；"
            "「只看层」按层隔离；<b>搜名字或 IP</b>能直接定位。<br>"
            "🔗 <b>链路全是真数据</b>：交换机之间来自 LLDP 实测 + 定时双向互测"
            "（<b>双向都通=蓝</b>、<b>任一侧不通=红</b>、未测=灰）；终端到接入口来自交换机 "
            "MAC 表实测定位（<b>虚线=没定位到、按域推断</b>）；云/出口通道用出口接口实时利用率"
            "与纳管通道最近运行时间。<br>"
            "⚡ 数据全读库与缓存（<b>不新采设备</b>，页面秒开）；每 60 秒静默刷新颜色与统计，"
            "结构有变化会提示重建场景。</div>")
    body = (f"<h2>🌐 整网 3D 架构（{st.get('nodes', 0)} 个节点 / {st.get('links', 0)} 条链路）"
            f"<a class='btn-sm' href='/topo' style='margin-left:10px'>🧭 交换机 3D 拓扑</a>"
            f"<a class='btn-sm' href='/vlan' style='margin-left:6px'>🧩 VLAN 关系图</a>"
            f"<a class='btn-sm' href='/arp' style='margin-left:6px'>📡 ARP / 对外流量</a></h2>"
            f"{note}{ctrl}{_nm_channel_html(st)}"
            "<div class='c3dwrap'><div id='c3d'></div>"
            "<div id='tip3d' class='tip3d'></div>"
            "<div id='info3d' class='info3d'></div></div>"
            f"<div class='legend'>{lg1}{lg2}</div>"
            "<script src='/static/three.min.js'></script>"
            "<script src='/static/OrbitControls.js'></script>"
            f"<script>window.NETMAP_DATA = {dj};</script>"
            f"<script>{NETMAP_JS}</script>")
    return page("整网 3D 架构", body, "netmap")


@app.route("/api/netmap")
@api_login_required
def api_netmap():
    """整网架构数据（页面每 60 秒静默拉一次，只用来刷新颜色与统计）。"""
    if not (is_admin() or user_perms()):
        return jsonify({"ok": False, "error": "no-perm"}), 403
    doms = [d for d in ("exhibition", "server") if can_read(d)]
    alert_doms = [d for d in DOMAIN_CN if can_read(d)]
    p = mon_netmap.build(doms, alert_doms=alert_doms)
    return jsonify({"ok": True, "stats": p.get("stats"),
                    "nodes": [{"id": n["id"], "status": n["status"],
                               "status_text": n.get("status_text") or "",
                               "alerts": n.get("alerts") or []} for n in p["nodes"]]})


ARP_STATBAR = (
    "<div class='arpbar' id='arpbar' data-base='{base}' data-age='{age}' data-auto='{auto}'>"
    "<span class='arpdot idle' id='arpdot'></span>"
    "<span id='arpmsg'>{msg}</span>"
    "<span class='arpdiff' id='arpdiff'></span>"
    "<span class='arpright'>"
    "<a class='btn-sm' href='#' id='arpfast'>⚡ 立即检测实时内容</a>"
    "<a class='btn-sm' href='/arp?refresh=1'>🔄 完整重新采集</a>"
    "<a class='btn-sm' href='/domain/switch'>← 交换机</a>"
    "</span></div>")


def _age_cn(age) -> str:
    """秒 -> 中文「多久以前」。"""
    if age is None:
        return "时间未知"
    if age < 60:
        return "刚刚"
    if age < 3600:
        return "%d 分钟前" % int(age // 60)
    if age < 86400:
        return "%d 小时前" % int(age // 3600)
    return "%d 天前" % int(age // 86400)


def _arp_live_kpi(probe, reg) -> dict:
    """实时探测值 -> KPI（登记识别率按探测到的 ARP 现算，口径与完整采集一致）。"""
    arp_keys = set()
    for item in (probe.get("arp") or []):
        k = mac_key(str(item).rsplit("|", 1)[-1])
        if k:
            arp_keys.add(k)
    hit = sum(1 for k in arp_keys if k in reg)
    fw = probe.get("fw") or {}
    wans = probe.get("wans") or []
    return {
        "arp_count": probe.get("arp_count", 0),
        "reg_hit": hit, "reg_arp": len(arp_keys), "reg_total": len(reg),
        "reg_rate": (round(hit * 100.0 / len(arp_keys)) if arp_keys else None),
        "fw_total": fw.get("total"), "fw_tcp": fw.get("tcp"), "fw_udp": fw.get("udp"),
        "wan_first": ("%s%%" % wans[0].get("usage")) if wans else None,
        "wan_sub": ("、".join("%s %s%%" % (w.get("if"), w.get("usage")) for w in wans)
                    or None),
    }


def _arp_rate_txt(r) -> str:
    """接入端口每秒流量（Mb/s）。无线 / 未定位到接入端口的终端无此数据。"""
    v = r.get("rate_mbps")
    if v is None:
        return "<span class='muted' title='无线终端或未定位到接入端口，无端口速率数据'>-</span>"
    if v < 0.1:
        return "&lt;0.1 Mb/s"
    return "%.1f Mb/s" % v


def _arp_pct_txt(r, fpct) -> str:
    """流量占比（主数字，按 Mb/s 归一化）+ 会话占比（灰色小字）。"""
    main = ("<span class='muted' title='无端口速率数据'>-</span>" if fpct is None
            else "%.1f%%" % fpct)
    return (main + "<div class='muted' style='font-size:11px'>会话 %s%%</div>"
            % (r.get("pct") or 0))


def _arp_inner(data, age) -> str:
    """#arpbody 的内容 —— 整页渲染与「片段加载实时内容」共用这一份。

    注意：这里**不放** <script>（innerHTML 替换后脚本不会执行），脚本挂在页面骨架里。
    """
    errs = "".join("<div class='flash err'>%s</div>" % _e(x)
                   for x in (data.get("errors") or []) if x) if data else ""
    last_err = mon_traffic.last_error()
    if last_err:
        errs += ("<div class='flash err'>上次完整采集失败：%s</div>" % _e(last_err))
    if not data:
        return (errs + "<div class='card muted'>尚无检测内容。首次完整采集约 2~3 分钟，"
                "完成后本页会自动加载；也可以点上方「⚡ 立即检测实时内容」先看实时数"
                "（约 15 秒）。</div>")

    fw = data.get("fw") or {}
    reg = mac_registry_map()
    top = data.get("top") or []
    # 页面侧再保序一次：即使缓存仍是旧口径（按会话数排），也按流量降序展示
    top = sorted(top, key=lambda r: (-(float(r.get("rate_mbps") or 0)),
                                    -int(r.get("sessions") or 0),
                                    str(r.get("ip") or "")))
    matched = sum(1 for r in top if reg.get(mac_key(r.get("mac"))))
    located = sum(1 for r in top if r.get("sw"))
    fdb = data.get("fdb") or {}
    arp_keys = {mac_key(e.get("mac")) for e in (data.get("arp") or [])} - {""}
    arp_hit = sum(1 for k in arp_keys if k in reg)
    rate = (arp_hit * 100.0 / len(arp_keys)) if arp_keys else 0.0
    wans = data.get("wans") or []
    kpi = (
        "<div class='kpi'>"
        "<div class='card'><div class='sub'>ARP 条目</div>"
        "<div class='big' id='k-arp'>%s</div>"
        "<div class='muted' id='k-arp-sub'>来自 %s</div></div>"
        "<div class='card'><div class='sub'>MAC 登记识别率</div>"
        "<div class='big' id='k-rate'>%.0f%%</div>"
        "<div class='muted' id='k-rate-sub'>ARP 中已登记 %s / %s；登记表共 %s 条</div></div>"
        "<div class='card'><div class='sub'>防火墙会话总数</div>"
        "<div class='big' id='k-fw'>%s</div>"
        "<div class='muted' id='k-fw-sub'>TCP %s · UDP %s</div></div>"
        "<div class='card'><div class='sub'>出口接口利用率</div>"
        "<div class='big' id='k-wan'>%s</div>"
        "<div class='muted' id='k-wan-sub'>%s</div></div>"
        "</div>") % (
        data.get("arp_count", 0), _e("、".join(mon_traffic.ARP_HOSTS)),
        rate, arp_hit, len(arp_keys), len(reg),
        fw.get("total", "-"), fw.get("tcp", "-"), fw.get("udp", "-"),
        ("%s%%" % wans[0].get("usage")) if wans else "-",
        _e("、".join("%s %s%%" % (w["if"], w["usage"]) for w in wans) or "-"),
    )

    # 流量占比分母 = 本表 TOP10 中所有有速率值的行之和（无速率的行显示 -）
    flow_total = sum(float(r.get("rate_mbps") or 0) for r in top)
    top_rows = ""
    for i, r in enumerate(top, 1):
        _fmb = r.get("rate_mbps")
        fpct = (_fmb * 100.0 / flow_total) if (flow_total > 0 and _fmb is not None) else None
        bar = int(min(100, (fpct or 0) * 3))     # 进度条按流量占比（视觉放大）
        hit = reg.get(mac_key(r.get("mac")))
        if hit:
            who = "<b>%s</b>" % _e(hit["name"])
            sub = " · ".join(x for x in (_e(hit.get("dept") or ""),
                                         _e(hit.get("dev_type") or "")) if x)
            if sub:
                who += "<div class='muted' style='font-size:11px'>%s</div>" % sub
            if hit.get("conflict"):
                who += ("<span class='pill warn' title='登记表中该 MAC 有多人：%s'>多人登记</span>"
                        % _e(hit.get("names") or ""))
        else:
            who = "<span class='pill unk'>未登记</span>"
        top_rows += (
            "<tr><td>%d</td><td>%s</td><td>%s</td>"
            "<td class='mono'>%s<div class='mono muted' style='font-size:11px'>%s</div></td>"
            "<td>%d</td><td class='muted'>%d</td>"
            "<td class='muted mono'>%s</td>"
            "<td class='mono'>%s</td>"
            "<td><span class='tpbar'><i style='width:%d%%'></i></span>%s</td></tr>"
            % (i, who, sw_cell(r), _e(r["ip"]), _e(r["mac"]),
               r["sessions"], r["dsts"], _e(r["ports"] or "-"),
               _arp_rate_txt(r), bar, _arp_pct_txt(r, fpct)))
    top_tbl = ("<table><thead><tr><th style='width:3%'>#</th><th style='width:14%'>使用人</th>"
               "<th style='width:18%'>接入交换机 / 接入点</th>"
               "<th style='width:13%'>内网 IP / MAC</th>"
               "<th style='width:7%' title='对外活跃会话数；流量相同时作为次排序依据'>对外会话</th>"
               "<th style='width:7%'>目的 IP 数</th>"
               "<th style='width:16%'>主要目的端口</th>"
               "<th style='width:10%' title='本表按此列从高到低排序（Mb/s）'>流量 ↓</th>"
               "<th style='width:11%' title='按流量（Mb/s）归一化；灰色小字为会话数占比（非流量占比）'>"
               "流量占比</th></tr></thead><tbody>"
               f"{top_rows or '<tr><td colspan=9 class=muted>暂无数据</td></tr>'}"
               "</tbody></table>")

    src_cn = "本地落盘快照" if data.get("_source") == "file" else "运行缓存"
    return (errs + kpi +
            f"<div class='hintbox'>使用人来自《MAC 地址登记列表》（已导入数据库，"
            f"当前 {len(reg)} 条）；接入交换机由各交换机的 MAC 地址表（FDB）定位 —— "
            f"本次扫描 <b>{fdb.get('switches', 0)}</b> 台交换机、"
            f"<b>{fdb.get('entries', 0)}</b> 条 MAC 表项，共定位 "
            f"<b>{fdb.get('located', 0)}</b> 个 MAC（其中无线客户端 "
            f"<b>{fdb.get('wlan', 0)}</b> 个，按 AC 的客户端表显示所在 AP）。<br>"
            f"内容检测于 <b>{_e(data.get('ts', ''))}</b>（{_age_cn(age)}，来源：{src_cn}），"
            f"完整采集耗时 {data.get('elapsed', '-')} 秒；打开本页会先显示上次内容、"
            f"并立即检测实时内容（约 15 秒），有变更自动加载；后台每 "
            f"{mon_traffic.CACHE_TTL // 60} 分钟也会完整采集一次。<br>"
            f"「流量」列 = 该 IP 接入交换机端口的实测每秒速率（两轮采集的入向+出向字节差值，"
            f"单位 Mb/s）；无线客户端不经过接入端口，显示 -。<br>"
            f"本表取「对外活跃会话数」前 {mon_traffic.TOP_N} 的终端，按「流量」从高到低排序；"
            f"「流量占比」按本表有效流量归一化，灰色小字为会话数占比；"
            f"会话多≠流量大：大量短连接小包会话多但流量小，少量长连接下载会话少但流量大。<br>"
            f"{_e(data.get('note', ''))}</div>"
            f"<h2>对外流量排名（前 {mon_traffic.TOP_N}）"
            f"<span class='muted' style='font-size:12px;margin-left:8px'>"
            f"使用人已识别 {matched} / {len(top)}；接入交换机已定位 {located} / {len(top)}</span>"
            f"</h2>{top_tbl}")


@app.route("/arp")
@login_required
def arp_view():
    """交换机 ARP + 防火墙对外流量联合分析（预加载上次内容 + 打开即检测实时内容）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    data, age = mon_traffic.read_cache()
    stale = mon_traffic.is_stale(data, age)
    force = bool(request.args.get("refresh"))          # 「完整重新采集」
    if (stale or force) and not mon_traffic.refreshing():
        mon_traffic.refresh_async()

    if request.args.get("frag"):                       # 片段：只回 #arpbody 的内容
        return Response(_arp_inner(data, age), mimetype="text/html; charset=utf-8")

    if data:
        msg = ("已预加载上次检测内容：<b>%s</b>（%s%s）；正在检测实时内容…"
               % (_e(data.get("ts")), _age_cn(age),
                  "，来自本地落盘快照" if data.get("_source") == "file" else ""))
    else:
        msg = "本地尚无检测内容；正在检测实时内容…"
    bar = (ARP_STATBAR
           .replace("{base}", _e((data or {}).get("ts") or ""))
           .replace("{age}", str(int(age) if age else 0))
           .replace("{auto}", str(int(ARP_AUTO_CHECK_SECONDS)))
           .replace("{msg}", msg))
    body = ("<h2>📡 ARP 与对外流量（TOP %d）</h2>" % mon_traffic.TOP_N
            + bar + "<div id='arpbody'>" + _arp_inner(data, age) + "</div>"
            + "<script>" + ARP_PAGE_JS + "</script>")
    return page("ARP / 对外流量", body, "arp")


@app.route("/api/arp/live")
@api_login_required
def api_arp_live():
    """打开页面时的「实时内容检测」：轻量探测 + 与上次快照比对。

    fresh  —— 本次答复里的探测是否新鲜（不新鲜说明后台正在跑，前端继续轮询）
    changed—— 是否检出变更；检出时服务端会**顺手触发完整采集**
    注意：探测比快照还旧时不算变更（不然是拿旧探测比新快照，方向反了）。
    """
    if not can_read("switch"):
        return jsonify({"ok": False, "error": "no-perm"}), 403
    force = str(request.args.get("force") or "") in ("1", "true", "yes")
    probe, p_age = mon_traffic.read_probe()
    fresh = bool(probe) and p_age is not None and p_age <= mon_traffic.PROBE_TTL
    if force:
        mon_traffic.probe_async(force=True)
        fresh = False            # 强制重测：本次答复用的是旧探测，等新的出来再说
    elif not fresh:
        mon_traffic.probe_async()
    data, c_age = mon_traffic.read_cache()
    base_ts = (data or {}).get("ts") or ""
    out = {"ok": True, "fresh": fresh, "running": mon_traffic.probe_running(),
           "base_ts": base_ts, "source": (data or {}).get("_source") or "",
           "cache_age": int(c_age) if c_age else None,
           "probe_age": int(p_age) if p_age is not None else None,
           "changed": False, "diff": []}
    if probe and ((not base_ts) or (str(probe.get("ts")) > base_ts)):
        try:
            out["kpi"] = _arp_live_kpi(probe, mac_registry_map())
        except Exception:
            pass
        out["probe"] = {k: v for k, v in probe.items() if k != "_at"}
        out["diff"] = mon_traffic.diff_probe(data, probe)
        out["changed"] = bool(out["diff"]) and fresh
        out["min_interval"] = ARP_REFRESH_MIN_SECONDS
        if out["changed"]:
            left = 0
            if c_age is not None:
                left = int(max(0, ARP_REFRESH_MIN_SECONDS - c_age))
            started = False
            if left <= 0:
                # 用返回值判断，别用 refreshing()：后台线程还没抢到锁时它是 False，
                # 会让「触发采集的那一次响应」误报成「被最小间隔挡住」（踩过）。
                started = mon_traffic.refresh_async()      # 已在跑则返回 False
            out["scheduled"] = bool(started or mon_traffic.refreshing())
            out["retry_in"] = 0 if out["scheduled"] else left
    out["refreshing"] = mon_traffic.refreshing()
    return jsonify(out)


@app.route("/api/arp/status")
@api_login_required
def api_arp_status():
    """采集状态：ready=有可用数据，running=采集进行中，ts=当前内容时间。"""
    data, age = mon_traffic.read_cache()
    return jsonify({"ok": True, "ready": data is not None and not mon_traffic.is_stale(data, age),
                    "running": mon_traffic.refreshing(),
                    "ts": (data or {}).get("ts") or "",
                    "source": (data or {}).get("_source") or "",
                    "age": int(age) if age else None})


@app.route("/api/device/<int:did>/rename", methods=["POST"])
@api_login_required
def api_device_rename(did):
    """修改设备名称（需该功能页面的修改权限）；置 name_locked，采集器不再回写覆盖。"""
    d = q("SELECT id, domain, name FROM device WHERE id=%s", (did,), one=True)
    if not d:
        return jsonify({"ok": False, "message": "设备不存在"}), 404
    if not can_write(d["domain"]):
        return jsonify({"ok": False, "message": "403：需要「%s」的修改权限"
                        % PERM_CN.get(d["domain"], d["domain"])}), 403
    j = request.get_json(silent=True) or {}
    name = (j.get("name") or "").strip()[:120]
    if not name:
        return jsonify({"ok": False, "message": "名称不能为空"})
    ex("UPDATE device SET name=%s, name_locked=1 WHERE id=%s", (name, did))
    _audit("device_rename", "%s#%s" % (d["domain"], did),
           "%s -> %s" % (d["name"], name), True)
    cache_bump("device")
    return jsonify({"ok": True, "name": name})


# ---------------- AI 助手 ----------------
AI_CFG = FILE_CFG.get("bot", {}).get("llm", {}) or {}

_AI_ACTION_DOC = """可用动作（必须输出 ```json 代码块，单一 JSON 对象，字段 action + args）：
1. {"action":"switch_view","args":{"ip":"198.51.100.2","commands":"display interface brief"}}   只读命令
2. {"action":"switch_config","args":{"ip":"198.51.100.2","commands":"system-view\\nvlan 100\\nquit"}}   配置命令（需交换机权限）
3. {"action":"dns_add","args":{"zone":"example.com","name":"demo","rtype":"A","value":"192.0.2.1","ttl":"600"}}   加记录
4. {"action":"dns_update","args":{"zone":"...","name":"...","rtype":"A","old_value":"旧值","value":"新值"}}   改记录
5. {"action":"dns_delete","args":{"zone":"...","name":"...","rtype":"A","old_value":"值"}}   删记录
6. {"action":"dns_query","args":{"name":"itops.example.com","rtype":"A"}}   解析查询
7. {"action":"nginx_read","args":{"path":"/usr/local/nginx/virtual/itops-example.conf"}}   读站点配置
8. {"action":"nginx_write","args":{"path":"...","content":"完整conf内容","reload":true}}   保存站点配置（自动 nginx -t，失败还原）
9. {"action":"nginx_test","args":{}}   仅校验语法；{"action":"nginx_reload","args":{}}   重载
9b. {"action":"nginx_search","args":{"q":"proxy_pass 198.51.100.97.50.133"}}   按**内容**搜站点配置
    （FTS5 全文索引，返回文件+行号+片段；空格=都要出现，-词=排除，"短语"=整句；只读）
10. {"action":"device_status","args":{"domain":"switch|ac|server|exhibition"}}   设备状态统计
11. {"action":"exh_status","args":{}}   展厅大屏状态清单
12. {"action":"alerts_list","args":{}}   未恢复告警清单（按你的权限过滤）
规则：写操作（2/3/4/5/8）会真实下发，平台按账号权限做校验（只读账号会被拒绝）；
建议先查询/读取确认现状，再给写动作；
commands 用 \\n 分隔多行；每次只输出一个动作块，等执行结果后再继续。"""


# 动作 → (所属模块, 所需级别)：r = 只读查询，w = 会真实下发/改数据
AI_ACTION_PERM = {
    "switch_view":   ("switch", "r"),
    "switch_config": ("switch", "w"),
    "dns_query":     ("dns", "r"),
    "dns_add":       ("dns", "w"),
    "dns_update":    ("dns", "w"),
    "dns_delete":    ("dns", "w"),
    "nginx_read":    ("nginx", "r"),
    "nginx_test":    ("nginx", "r"),
    "nginx_search":  ("nginx", "r"),      # 搜配置内容（FTS5 索引，只读）
    "nginx_write":   ("nginx", "w"),
    "nginx_reload":  ("nginx", "w"),
    "exh_status":    ("exhibition", "r"),
    "device_status": ("switch", "r"),      # 实际按 args.domain 判定，见 _ai_perm_check
}


def _ai_perm_check(action, args):
    """AI 动作分权校验 -> (是否允许, 拒绝原因)。写动作要求「可修改」级别。"""
    if action == "device_status":
        dom = str((args or {}).get("domain") or "switch").strip()
        if dom not in DOMAIN_CN:
            return False, "未知设备域「%s」" % dom
        if not can_read(dom):
            return False, "需要「%s」的查看权限（当前账号无）" % PERM_CN.get(dom, dom)
        return True, ""
    ent = AI_ACTION_PERM.get(action)
    if not ent:
        return True, ""        # 未知动作交给 _ai_exec 报"未知动作"
    dom, lvl = ent
    if lvl == "w":
        if not can_write(dom):
            lv = perm_level(dom)
            return False, "需要「%s」的修改权限（当前账号：%s）" % (
                PERM_CN[dom], PERM_LEVEL_CN.get(lv, "无权限"))
    elif not can_read(dom):
        return False, "需要「%s」的查看权限（当前账号无）" % PERM_CN[dom]
    return True, ""


def _ai_system_prompt() -> str:
    m = user_perm_map()
    w = [PERM_CN[k] for k in PERM_KEYS if m.get(k) == "w"]
    r = [PERM_CN[k] for k in PERM_KEYS if m.get(k) == "r"]
    n = [PERM_CN[k] for k in PERM_KEYS if k not in m]
    ctx = ["你是「IT统一运维平台」的 AI 运维助手，内嵌在网页里帮运维人员完成操作。",
           "当前登录用户的页面权限（必须严格遵守）：",
           "- 可修改：" + ("、".join(w) or "无"),
           "- 只读：" + ("、".join(r) or "无"),
           "- 无权限：" + ("、".join(n) or "无"),
           "硬性规则：对「只读」或「无权限」的模块，只允许输出只读查询动作"
           "（switch_view / dns_query / nginx_read / nginx_test / device_status / exh_status），"
           "严禁输出任何写动作（switch_config / dns_add / dns_update / dns_delete / "
           "nginx_write / nginx_reload）；即使用户明确要求，也要说明权限不足，"
           "并给出只读的替代方案。平台会在执行时再次校验，越权动作会被拒绝。"]
    try:
        sw = q("""SELECT host, name, role FROM device
                  WHERE domain='switch' AND enabled=1 ORDER BY code LIMIT 40""")
        ctx.append("交换机清单（ip | 名称 | 角色）：\n" +
                   "\n".join("%s | %s | %s" % (r["host"], r["name"], r["role"]) for r in sw))
    except Exception:
        pass
    try:
        zones = [z["zone"] for z in mon_dns.list_zones()][:20]
        ctx.append("DNS zone（部分）：%s" % "、".join(zones))
    except Exception:
        pass
    try:
        nfs = [f["path"] for f in mon_nginx.list_confs()
               if "itops" in f["name"] or "example" in f["name"]][:15]
        ctx.append("Nginx 站点 conf（与本平台相关，全部文件可经 nginx_read 列目录名后读取）：%s"
                   % "、".join(nfs))
    except Exception:
        pass
    return "\n\n".join(ctx) + "\n\n" + _AI_ACTION_DOC


def _ai_call(messages):
    url = AI_CFG.get("base_url", "").rstrip("/") + "/chat/completions"
    payload = {"model": AI_CFG.get("model", "deepseek-v3.2"),
               "messages": messages, "stream": False,
               "max_tokens": int(AI_CFG.get("max_tokens", 1200)),
               "temperature": float(AI_CFG.get("temperature", 0.4))}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + AI_CFG.get("api_key", "")})
    with urllib.request.urlopen(req, timeout=int(AI_CFG.get("timeout", 60))) as r:
        data = json.loads(r.read().decode("utf-8"))
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    return (msg.get("content") or "").strip()


_AI_ACTION_RE = re.compile(r"```(?:json|action)\s*(\{.*?\})\s*```", re.S)


def _parse_actions(text):
    acts = []
    for m in _AI_ACTION_RE.finditer(text or ""):
        try:
            d = json.loads(m.group(1))
            if isinstance(d, dict) and d.get("action"):
                acts.append(d)
        except Exception:
            pass
    return acts[:3]


def _cmds_of(args):
    c = args.get("commands") or args.get("command") or ""
    if isinstance(c, str):
        return [x.strip() for x in c.splitlines() if x.strip()]
    return [str(x) for x in (c or []) if str(x).strip()]


def _ai_exec(action, args):
    """执行 AI 动作（含权限校验），返回 (ok, 文本结果)。"""
    allowed, why = _ai_perm_check(action, args)
    if not allowed:
        _audit("ai_denied_" + str(action),
               json.dumps(args, ensure_ascii=False)[:190], why, False)
        return False, "403：%s" % why
    if action == "switch_view":
        ip = str(args.get("ip") or "").strip()
        cmds = _cmds_of(args) or ["display version"]
        try:
            out = mon_cli.exec_commands(ip, cmds, "view")
        except Exception as e:
            notify_switch_fail(ip, "", "view", cmds, str(e))
            return False, "执行失败：%s" % e
        return True, "在 %s 执行 %s：\n%s" % (ip, cmds, out[-6000:])
    if action == "switch_config":
        ip = str(args.get("ip") or "").strip()
        cmds = _cmds_of(args)
        if not cmds:
            return False, "commands 为空"
        try:
            out = mon_cli.exec_commands(ip, cmds, "config")
        except Exception as e:
            notify_switch_fail(ip, "", "config", cmds, str(e))
            _audit("ai_cli_config", ip, "\n".join(cmds), False)
            return False, "执行失败：%s" % e
        errs = _cli_err_lines(out)
        _audit("ai_cli_config", ip, "\n".join(cmds) + "\n----\n" + out[-3000:],
               not errs)
        if errs:
            notify_switch_fail(ip, "", "config", cmds, "设备报错：%s" % errs)
            return True, "已在 %s 下发配置命令，但设备返回错误：%s\n回显：\n%s" % (
                ip, errs, out[-6000:])
        return True, "已在 %s 下发配置命令：\n%s\n回显：\n%s" % (ip, cmds, out[-6000:])
    if action in ("dns_add", "dns_update", "dns_delete"):
        r = mon_dns.zone_edit(str(args.get("zone")), action.split("_")[1],
                              str(args.get("name")), str(args.get("rtype") or "A"),
                              str(args.get("value") or ""),
                              str(args.get("old_value") or ""),
                              str(args.get("ttl") or ""))
        _audit("ai_" + action, args.get("zone") + "/" + str(args.get("name")),
               json.dumps(args, ensure_ascii=False), bool(r.get("ok")))
        return bool(r.get("ok")), r.get("message", json.dumps(r, ensure_ascii=False))
    if action == "dns_query":
        r = mon_dns.dns_query(str(args.get("name")), str(args.get("rtype") or "A"))
        return True, "%s %s → %s" % (r["name"], r["rtype"],
                                     r["answers"] or ["（无记录）"])
    if action == "nginx_read":
        p = str(args.get("path") or "").strip()
        return True, "%s 内容：\n%s" % (p, mon_nginx.read_conf(p)[:8000])
    if action == "nginx_search":
        qq = str(args.get("q") or args.get("query") or "").strip()
        if not qq:
            return False, "缺少 q（要搜的内容）"
        try:
            mx = min(int(args.get("limit") or 30), 100)
        except (TypeError, ValueError):
            mx = 30
        mon_nginx.sync_index()
        r = mon_nginx.search(qq, limit=mx, per_file=int(args.get("per_file") or 3),
                            dir_prefix=str(args.get("dir") or ""),
                            regex=bool(args.get("regex")))
        if r.get("error"):
            return False, r["error"]
        if not r["files"]:
            return True, "Nginx 配置内容里没有匹配「%s」的行（索引 %s 行）" % (
                qq, r.get("ms"))
        lines = ["Nginx 配置检索「%s」：命中 %d 个文件 / %d 处（%d ms）"
                 % (qq, r["files"], r["total"], r["ms"])]
        for f in r["results"]:
            lines.append("● %s（命中 %d 处）" % (f["path"], f["total"]))
            for h in f["hits"]:
                sn = h["snippet"].replace("<<", "【").replace(">>", "】")
                lines.append("    %sL%d: %s" % ("文件名 " if h["lineno"] == 0 else "", 
                                                h["lineno"], sn[:200]))
        return True, "\n".join(lines[:120])
    if action == "nginx_write":
        r = mon_nginx.write_conf(str(args.get("path")), str(args.get("content") or ""),
                                 bool(args.get("reload", True)))
        _audit("ai_nginx_write", args.get("path"), r.get("message", ""), r.get("ok"))
        cache_bump("nginx")
        return r["ok"], r["message"]
    if action == "nginx_test":
        ok, out = mon_nginx.test_config()
        return ok, "nginx -t：%s" % out
    if action == "nginx_reload":
        ok, out = mon_nginx.reload_service()
        _audit("ai_nginx_reload", mon_nginx.CFG.get("host"), out, ok)
        return ok, out
    if action == "device_status":
        dom = str(args.get("domain") or "switch")
        cnt = dom_counts().get(dom, {})
        devs = q("""SELECT name, host, s.status, s.status_text FROM device d
                    LEFT JOIN device_status s ON s.device_id=d.id
                    WHERE d.domain=%s AND d.enabled=1 ORDER BY s.status, name LIMIT 60""",
                 (dom,))
        return True, "%s 共 %s 台：%s" % (
            DOMAIN_CN.get(dom, dom), cnt.get("total", 0),
            "；".join("%s(%s)" % (r["name"], STATUS_CN.get(r["status"] or "unknown",
                                                          r["status"])) for r in devs))
    if action == "alerts_list":
        doms = [d for d in DOMAIN_CN if can_read(d)]
        if not doms:
            return False, "403：当前账号没有任何设备域的查看权限"
        ph = ",".join(["%s"] * len(doms))
        rows = q("""SELECT a.*, d.name dev_name FROM alert_event a
                    LEFT JOIN device d ON d.id = a.device_id
                    WHERE a.status IN ('firing','acked') AND a.domain IN (""" + ph + """)
                    ORDER BY a.started_at DESC LIMIT 40""", tuple(doms))
        if not rows:
            return True, "当前没有未恢复的告警"
        return True, "未恢复告警 %d 条：\n" % len(rows) + "\n".join(
            "%s｜%s %s｜%s｜%s（%s）" % (LEVEL_CN.get(r["level"], r["level"]),
                                       DOMAIN_CN.get(r["domain"], r["domain"]),
                                       r["dev_name"] or "-", r["title"],
                                       r["status"], r["started_at"])
            for r in rows)
    if action == "exh_status":
        devs = q("""SELECT name, host, s.status, s.status_text FROM device d
                    LEFT JOIN device_status s ON s.device_id=d.id
                    WHERE d.domain='exhibition' AND d.enabled=1
                    ORDER BY s.status, name""")
        bad = [r for r in devs if r["status"] not in ("ok",)]
        return True, "展厅大屏 %d 台，异常 %d 台：%s" % (
            len(devs), len(bad),
            "；".join("%s %s(%s)" % (r["name"], r["host"], r["status"]) for r in bad)
            or "全部正常")
    return False, "未知动作 %s" % action


@app.route("/ai")
@login_required
def ai_view():
    """AI 助手已改为全站右下角悬浮窗（原独立页面保留跳转，避免旧书签 404）。"""
    flash("AI 助手已内嵌到每个页面右下角，点 🤖 图标即可使用")
    return redirect(url_for("home"))


@app.route("/api/ai/chat", methods=["POST"])
@api_login_required
def api_ai_chat():
    j = request.get_json(silent=True) or {}
    hist = (j.get("messages") or [])[-12:]
    if not hist or hist[-1].get("role") != "user":
        return jsonify({"ok": False, "message": "没有用户消息"})
    full = [{"role": "system", "content": _ai_system_prompt()}]
    for m in hist:
        if m.get("role") in ("user", "assistant") and m.get("content"):
            full.append({"role": m["role"], "content": str(m["content"])[:6000]})
    try:
        reply = _ai_call(full)
    except Exception as e:
        return jsonify({"ok": False, "message": "AI 接口调用失败：%s" % e})
    allowed, blocked = [], []
    for a in _parse_actions(reply):
        good, why = _ai_perm_check(a.get("action"), a.get("args") or {})
        if good:
            allowed.append(a)
        else:
            blocked.append({"action": a.get("action"), "args": a.get("args") or {},
                            "reason": why})
    return jsonify({"ok": True, "reply": reply, "actions": allowed, "blocked": blocked})


@app.route("/api/exhibition/log_ai", methods=["POST"])
@api_login_required
def api_exhibition_log_ai():
    """AI 分析展厅播控电脑最近 24h 的错误日志（只读，不做任何操作）。"""
    if not can_read("exhibition"):
        return jsonify({"ok": False, "message": "没有展厅权限"}), 403
    agg = _ev_agg_24h()
    if not agg["detail"]:
        return jsonify({"ok": True, "reply": "<p>最近 24 小时没有采集到任何错误级事件 ✅</p>"})
    lines = []
    for g in agg["hits"][:12]:
        lines.append("- [%s] %s 事件ID=%s 共%d次（最近 %s）： %s"
                     % (g["cat"], g["provider"], g["event_id"], g["count"],
                        g["last"], g["sample"][:110]))
    sample_lines = []
    for d in agg["detail"][:30]:
        sample_lines.append("%s [%s] %s #%s %s" % (d["t"], d["cat"], d["p"], d["i"], d["m"][:80]))
    sys_prompt = (
        "你是机房运维专家。下面是展厅一台 Windows 播控电脑（%s）最近 24 小时的错误级事件日志"
        "聚合统计与明细样例。请用简体中文输出：① 整体健康度一句话结论；② 逐类分析各错误的"
        "可能影响与根因（结合展厅大屏播放场景）；③ 建议的处置动作（按优先级，具体可执行）。"
        "保持简洁，用小标题+短列表，不要输出代码块。" % agg["host"])
    user_msg = ("聚合统计：\n" + "\n".join(lines) +
                "\n\n明细样例（前 30 条）：\n" + "\n".join(sample_lines))
    try:
        reply = _ai_call([{"role": "system", "content": sys_prompt},
                          {"role": "user", "content": user_msg[:8000]}])
    except Exception as e:
        return jsonify({"ok": False, "message": "AI 接口调用失败：%s" % e})
    try:
        import markdown as _md
        reply_html = _md.markdown(reply, extensions=["fenced_code", "tables"])
    except Exception:
        reply_html = "<p>" + reply.replace("\n", "<br>") + "</p>"
    return jsonify({"ok": True, "reply": reply_html})


@app.route("/api/ai/exec", methods=["POST"])
@api_login_required
def api_ai_exec():
    j = request.get_json(silent=True) or {}
    act = j.get("action") or {}
    name = str(act.get("action") or "")
    args = act.get("args") or {}
    if not isinstance(args, dict):
        return jsonify({"ok": False, "message": "args 必须是对象"})
    try:
        ok, result = _ai_exec(name, args)
    except Exception as e:
        ok, result = False, "执行异常：%s" % e
        _audit("ai_" + name, json.dumps(args, ensure_ascii=False)[:190], result, False)
    return jsonify({"ok": ok, "result": result[:8000]})


# 上报 API（展厅大屏采集机 → 服务器）；自身带 Token，不走登录
# --------------------------------------------------------------------------
def _ack_cleanup():
    """清理已过期的"人工确认"：把确认期已过的屏恢复成上报状态。"""
    try:
        rows = q("SELECT device_id, raw_status, raw_text FROM device_ack WHERE ack_until IS NOT NULL AND ack_until <= NOW()")
        for r in rows:
            ex("""UPDATE device_status SET status=%s, status_text=%s WHERE device_id=%s""",
               (r["raw_status"] or "unknown", r["raw_text"] or "确认已过期，等待下一轮上报", r["device_id"]))
            ex("DELETE FROM device_ack WHERE device_id=%s", (r["device_id"],))
    except Exception:
        pass


def _ack_apply(target, action, items=None, by="钉钉按钮", hours=24):
    """钉钉侧「确认无异常 / 撤销」同步到平台：改 device_status 为已确认并记录。"""
    tgt = (target or "").strip()
    if not tgt:
        return False, "缺少目标"
    d = q("""SELECT id, name FROM device WHERE domain='exhibition' AND (name=%s OR code=%s)
             ORDER BY id LIMIT 1""", (tgt, tgt), one=True)
    if not d:
        return False, "平台没有匹配的展厅设备：%s" % tgt
    did, dname = d["id"], d["name"]

    if str(action) == "undo":
        row = q("SELECT raw_status, raw_text FROM device_ack WHERE device_id=%s", (did,), one=True)
        ex("DELETE FROM device_ack WHERE device_id=%s", (did,))
        if row:
            ex("UPDATE device_status SET status=%s, status_text=%s WHERE device_id=%s",
               (row["raw_status"] or "unknown",
                (row["raw_text"] or "已撤销人工确认，等待下一轮上报"), did))
        # 撤销确认 → 之前被标记的告警恢复 firing，清掉 ack 痕迹。
        # （与ack分支对称；否则网页告警页会留一条永远"已确认"的幽灵记录）
        ex("""UPDATE alert_event SET status='firing', acked_by='', acked_at=NULL
              WHERE device_id=%s AND status='acked'""", (did,))
        return True, "已撤销「%s」的人工确认，状态恢复" % dname

    ktxt = "、".join("屏%s %s" % (i[0], ANOMALY_CN.get(i[1], i[1]))
                     if isinstance(i, (list, tuple)) and len(i) >= 2
                     else "屏%s" % i if isinstance(i, (list, tuple))
                     else str(i) for i in (items or [])) or "已确认"
    until = datetime.now() + timedelta(hours=max(1, int(hours or 24)))
    cur = q("SELECT status, status_text FROM device_status WHERE device_id=%s", (did,), one=True) or {}
    ex("""INSERT INTO device_ack (device_id, kinds, ack_until, by_user, raw_status, raw_text)
          VALUES (%s,%s,%s,%s,%s,%s)
          ON DUPLICATE KEY UPDATE kinds=VALUES(kinds), ack_until=VALUES(ack_until),
          by_user=VALUES(by_user), ts=NOW()""",
       (did, ktxt[:255], until, (by or "")[:60],
        cur.get("status") if cur.get("status") not in (None, "acked") else "warn",
        (cur.get("status_text") or "")[:255]))
    ack_text = "人工确认无异常（%s；%s；有效至 %s）" % (
        ktxt[:120], by or "", until.strftime("%m-%d %H:%M"))
    ex("""INSERT INTO device_status (device_id, status, status_text, metrics_json, last_seen)
          VALUES (%s,'acked',%s,'{}',NOW())
          ON DUPLICATE KEY UPDATE status='acked', status_text=VALUES(status_text)""",
       (did, ack_text))
    # ⚠ 关键：网页告警页（/alerts）读的是 alert_event 的 status/acked_by/acked_at，
    #   不是 device_status。只改 device_ack + device_status 的话，网页告警列表
    #   仍显示 firing，用户点钉钉「确认无异常」后网页看不到同步（2026-11-23 踩过）。
    #   这里把该设备所有 firing 告警一并标记 acked，网页与钉钉同时显示已确认。
    ex("""UPDATE alert_event SET status='acked', acked_by=%s, acked_at=NOW()
          WHERE device_id=%s AND status='firing'""", ((by or "钉钉按钮")[:60], did))
    cache_bump("device")
    return True, "「%s」已标记为 人工确认无异常（%s 到期）" % (dname, until.strftime("%m-%d %H:%M"))


def need_token(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if UPLOAD_TOKEN and request.headers.get("X-Token") != UPLOAD_TOKEN:
            return jsonify({"ok": False, "error": "bad token"}), 401
        return fn(*a, **kw)
    return inner


# ---- 展厅播控电脑事件日志（采集机 eventlog_monitor 上报）----
# 分类正则与展厅监控 eventlog_monitor 保持一致（此处独立实现，避免跨机依赖）
_EV_HW_RE = re.compile(
    r"whea-logger|^disk$|^ntfs$|volmgr|volsnap|kernel-pnp|kernel-power|acpi|iaStor|"
    r"stornvme|nvme|^pci|hardware|e1dexpress|netwtw|^usb|disk space|netbt|browser", re.I)
_EV_CHROME_RE = re.compile(r"chrome|google", re.I)
_EV_APPERR = {"application error", "windows error reporting", ".net runtime"}


def _ev_classify(provider: str, message: str) -> str:
    p, m = str(provider or ""), str(message or "")
    if _EV_CHROME_RE.search(p) or _EV_CHROME_RE.search(m):
        return "chrome"
    if _EV_HW_RE.search(p):
        return "hardware"
    if p.strip().lower() in _EV_APPERR and _EV_CHROME_RE.search(m):
        return "chrome"
    return "other"


def _ev_digest(rec: dict) -> str:
    key = "|".join((str(rec.get("log") or ""), str(rec.get("t") or ""),
                    str(rec.get("p") or ""), str(rec.get("i") or ""),
                    str(rec.get("m") or "")[:120]))
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:12]


@app.route("/api/exhibition/eventlog", methods=["POST"])
@need_token
def api_exhibition_eventlog():
    """展厅监控采集机上报播控电脑事件日志（JSON：host/at/error/events）。"""
    data = request.get_json(silent=True) or {}
    host = (data.get("host") or "").strip()
    if not host:
        return jsonify({"ok": False, "error": "missing host"}), 400
    events = data.get("events") or []
    n_new = 0
    try:
        for e in events[:800]:
            try:
                etime = datetime.strptime(str(e.get("t")), "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            cat = _ev_classify(e.get("p"), e.get("m"))
            ex("""INSERT IGNORE INTO exhibition_eventlog
                  (host, log_name, etime, provider, event_id, message, digest, category)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
               (host, str(e.get("log") or "")[:32], etime,
                str(e.get("p") or "")[:120], int(e.get("i") or 0),
                str(e.get("m") or "")[:500], _ev_digest(e), cat))
            n_new += 1
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:200]}), 500
    return jsonify({"ok": True, "received": len(events), "stored": n_new})


def _ev_agg_24h(host: str = "192.0.2.20", hours: int = 24) -> dict:
    """24h 事件：按 (category, provider, event_id, 消息模板) 聚合 + 明细。"""
    rows = q("""SELECT log_name, etime, provider, event_id, message FROM exhibition_eventlog
                WHERE host=%s AND etime >= NOW() - INTERVAL %s HOUR
                ORDER BY etime DESC LIMIT 2000""", (host, int(hours)))
    groups, detail = {}, []
    for r in rows:
        cat = _ev_classify(r["provider"], r["message"])
        msg = re.sub(r"\s+", " ", str(r["message"] or ""))
        key = (cat, str(r["provider"] or "").lower(), int(r["event_id"] or 0),
               re.sub(r"\d+", "#", msg)[:100])
        g = groups.setdefault(key, {"cat": cat, "provider": r["provider"],
                                    "event_id": r["event_id"], "count": 0,
                                    "last": "", "sample": msg[:160]})
        g["count"] += 1
        t = str(r["etime"])
        if t > g["last"]:
            g["last"] = t
        detail.append({"t": t, "log": r["log_name"], "p": r["provider"],
                       "i": r["event_id"], "cat": cat, "m": msg[:200]})
    hits = sorted(groups.values(), key=lambda x: -x["count"])
    return {"hits": hits, "detail": detail,
            "total": len(detail), "host": host}


@app.route("/exhibition/log")
@login_required
def exhibition_log_view():
    """展厅 → 事件日志：播控电脑 Windows 错误日志 + AI 分析。"""
    if not can_read("exhibition"):
        flash("当前账号没有展厅权限")
        return redirect(url_for("home"))
    agg = _ev_agg_24h()
    stat = {"total": agg["total"],
            "hardware": sum(1 for x in agg["detail"] if x["cat"] == "hardware"),
            "chrome": sum(1 for x in agg["detail"] if x["cat"] == "chrome"),
            "other": sum(1 for x in agg["detail"] if x["cat"] == "other")}
    hits = [g for g in agg["hits"] if g["cat"] in ("hardware", "chrome")]
    dj = json.dumps({"hits": agg["hits"], "detail": agg["detail"][:400],
                     "total": agg["total"], "host": agg["host"]},
                    ensure_ascii=False)
    body = (
        f"<h2>📜 展厅 · 播控电脑事件日志</h2>"
        f"<p class='plain'>数据来源：展厅监控采集机每 30 分钟上报（{agg['host']} 的 Windows 事件日志，"
        f"严重+错误级）。<b>同一错误 24 小时内超过 2 次会在钉钉群告警</b>；本页可查看明细并让 AI 分析。</p>"
        f"<div class='statbar'>"
        f"<span class='pill ok'>近 24h 共 <b>{stat['total']}</b> 条</span>"
        f"<span class='pill warn'>🧱 硬件类 <b>{stat['hardware']}</b></span>"
        f"<span class='pill warn'>🌐 Chrome 类 <b>{stat['chrome']}</b></span>"
        f"<span class='pill unk'>其它 <b>{stat['other']}</b></span>"
        f"<button class='btn-sm' type='button' id='btnAILog'>🤖 AI 分析最近 24h 错误</button>"
        f"</div>"
        f"<h3>高频错误（24h，按次数排序，仅硬件/Chrome 参与告警判定）</h3>"
        + ("".join(
            f"<table><tr><th>分类</th><th>来源</th><th>事件ID</th><th>次数</th><th>最近发生</th><th>样例消息</th></tr>"
            f"<tr><td>{'🧱 硬件' if g['cat']=='hardware' else ('🌐 Chrome' if g['cat']=='chrome' else '其它')}</td>"
            f"<td>{_e(g['provider'])}</td><td>{g['event_id']}</td><td><b>{g['count']}</b></td>"
            f"<td>{_e(g['last'][5:16])}</td><td>{_e(g['sample'][:120])}</td></tr></table>"
            for g in hits) if hits else "<p class='plain'>24h 内没有硬件/Chrome 类错误 ✅</p>")
        + f"<div id='aiOut' class='plain'></div>"
        f"<h3>事件明细（最近 {min(400, len(agg['detail']))} 条）</h3>"
        f"<p class='plain'>分类筛选：<select id='catSel' class='btn-sm'>"
        f"<option value=''>全部</option><option value='hardware'>🧱 硬件</option>"
        f"<option value='chrome'>🌐 Chrome</option><option value='other'>其它</option></select>"
        f"　关键词：<input id='kwSel' class='btn-sm' placeholder='来源 / 消息' style='width:180px'></p>"
        f"<table id='evTbl'><thead><tr><th>时间</th><th>日志</th><th>分类</th><th>来源</th>"
        f"<th>ID</th><th>消息</th></tr></thead><tbody>"
        + "".join("<tr data-cat='%s'><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                  % (d["cat"], _e(d["t"][5:16]), _e(d["log"]),
                     "🧱 硬件" if d["cat"] == "hardware" else ("🌐 Chrome" if d["cat"] == "chrome" else "其它"),
                     _e(d["p"]), d["i"], _e(d["m"][:130]))
                  for d in agg["detail"])
        + "</tbody></table>"
        + "<script>window.EVDATA = " + json.dumps(hits, ensure_ascii=False) + ";</script>"
    )
    return page("展厅事件日志", body, page_id="exhibition_log")


_EV_LOG_JS = r"""
(function () {
  function $(id) { return document.getElementById(id); }
  var catSel = $('catSel'), kwSel = $('kwSel'), tbl = $('evTbl');
  function applyFilter() {
    var cat = catSel ? catSel.value : '';
    var kw = (kwSel && kwSel.value || '').toLowerCase();
    var rows = tbl ? tbl.tBodies[0].rows : [];
    for (var i = 0; i < rows.length; i++) {
      var ok = (!cat || rows[i].getAttribute('data-cat') === cat);
      if (ok && kw) { ok = rows[i].textContent.toLowerCase().indexOf(kw) >= 0; }
      rows[i].style.display = ok ? '' : 'none';
    }
  }
  if (catSel) { catSel.onchange = applyFilter; }
  if (kwSel) { kwSel.oninput = applyFilter; }
  var btn = $('btnAILog'), out = $('aiOut');
  if (btn) {
    btn.onclick = function () {
      btn.disabled = true; btn.textContent = '🤖 AI 分析中…';
      out.innerHTML = '<p class="plain">正在调用 AI（' + AI_MODEL_NAME + '）分析最近 24h 错误日志…</p>';
      fetch('/api/exhibition/log_ai', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
      }).then(function (r) { return r.json(); }).then(function (j) {
        btn.disabled = false; btn.textContent = '🤖 AI 分析最近 24h 错误';
        if (!j.ok) { out.innerHTML = '<p class="plain">❌ ' + (j.message || '分析失败') + '</p>'; return; }
        var div = document.createElement('div');
        div.className = 'plain'; div.innerHTML = j.reply;
        out.innerHTML = '';
        out.appendChild(div);
      }).catch(function (e) {
        btn.disabled = false; btn.textContent = '🤖 AI 分析最近 24h 错误';
        out.innerHTML = '<p class="plain">❌ 请求失败：' + e + '</p>';
      });
    };
  }
})();
"""

@app.route("/api/exhibition/ack", methods=["POST"])
@need_token
def api_exhibition_ack():
    """展厅巡检侧同步"人工确认无异常"（钉钉按钮/机器人指令）。

    body: {"target": 目标名, "action": "ack"|"undo", "items": [[屏号,"异常类型"], ...],
           "by": "钉钉按钮", "hours": 24}
    """
    j = request.get_json(silent=True) or {}
    try:
        ok, msg = _ack_apply(j.get("target"), j.get("action") or "ack", j.get("items"),
                             j.get("by") or "钉钉按钮", j.get("hours") or 24)
    except Exception as e:
        return jsonify({"ok": False, "message": "处理失败：%s" % e}), 500
    return jsonify({"ok": ok, "message": msg})


@app.route("/favicon.ico")
def _favicon_ico():
    """站点图标（免登录）：ITOPS 品牌徽标（齿轮 + 云 + 服务器 + 心跳线）。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"), "favicon.ico",
                               mimetype="image/x-icon")


@app.route("/favicon.svg")
def _favicon_svg():
    """SVG 外壳的站点图标（内嵌位图，保证 `type=image/svg+xml` 的 link 有效）。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"), "favicon.svg",
                               mimetype="image/svg+xml")


@app.route("/api/device/reconnect", methods=["POST"])
@login_required
def api_device_reconnect():
    """网页「🔌 重连」：对单台设备立刻做一次连通性检测（手工重连）。

    成功 → 清零离线连续计数 + 解除该设备的「离线」类告警 + 状态置为在线；
    失败 → 只把结果写进状态文本，**不累加连续计数**（人工动作不该加速告警）。
    """
    import mon_reconnect as RC
    j = request.get_json(silent=True) or {}
    try:
        did = int(j.get("id") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "缺少设备 id"})
    row = q("SELECT domain, name FROM device WHERE id=%s", (did,), one=True)
    if not row:
        return jsonify({"ok": False, "message": "设备不存在"})
    if row["domain"] not in RC.SUPPORTED:
        return jsonify({"ok": False, "message": "该类型不支持手工重连"})
    if not can_write(row["domain"]):
        return jsonify({"ok": False,
                        "message": "需要「%s」的修改权限" % PERM_CN.get(row["domain"],
                                                                    row["domain"])})
    try:
        c = connect()
        with c.cursor() as cur:
            res = RC.reconnect(cur, did)
        c.commit()
        c.close()
    except Exception as e:
        return jsonify({"ok": False, "message": "重连执行失败：%s" % e})
    _audit("reconnect", "device#%s %s" % (did, row.get("name") or ""),
           res.get("detail", ""), bool(res.get("reachable")))
    cache_bump("device")
    return jsonify({"ok": True, "reachable": bool(res.get("reachable")),
                    "message": res.get("detail", "")})


@app.route("/apple-touch-icon.png")
def _apple_touch_icon():
    """iOS 添加到主屏时用的图标。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"),
                               "apple-touch-icon.png", mimetype="image/png")


@app.route("/favicon-192.png")
def _favicon_png192():
    """PNG 版图标（Android / PWA / 部分浏览器优先取 PNG）。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"), "favicon-192.png",
                               mimetype="image/png")


@app.route("/favicon-512.png")
def _favicon_png512():
    """PNG 版图标 512×512（Android / PWA 取用）。"""
    return send_from_directory(os.path.join(BASE_DIR, "static"),
                               "favicon-512.png", mimetype="image/png")


@app.route("/static/<path:rel>")
@login_required
def static_asset(rel):
    """页面用的本地静态资源（three.js 等），登录后可见。"""
    rel = rel.replace("\\", "/")
    if ".." in rel or rel.startswith("/"):
        abort(404)
    return send_from_directory(os.path.join(BASE_DIR, "static"), rel)


@app.route("/api/health")
def api_health():
    """存活探针：匿名只能拿到 {"ok": bool}；带令牌或已登录才给详情。"""
    ok = True
    try:
        q("SELECT 1", one=True)
    except Exception:
        ok = False
    tok = request.headers.get("X-Token") or ""
    detailed = (current_user() is not None
                or (tok and UPLOAD_TOKEN and secrets.compare_digest(tok, UPLOAD_TOKEN)))
    if not detailed:
        return jsonify({"ok": ok})
    return jsonify({"ok": ok, "time": datetime.now().isoformat(timespec="seconds"),
                    "shots_root": SHOTS_ROOT})


@app.route("/api/upload", methods=["POST"])
@need_token
def api_upload():
    """展厅采集机上报一轮结果（JSON）+ 异常截图（可选 multipart）。

    JSON body:
    {"target": "左1上", "time": "2026-09-19 14:00:00", "screens": [
        {"index":1,"status":"crash","detail":"...","shot":"left1a_140000/screen1_crash.png"}]}
    截图通过 multipart 字段 files 上传，文件名即 rel_path。
    """
    raw = request.form.get("payload") or (request.get_data(as_text=True) or "{}")
    try:
        data = json.loads(raw)
    except Exception:
        return jsonify({"ok": False, "error": "bad json"}), 400

    target = (data.get("target") or "").strip()
    when = data.get("time") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not target:
        return jsonify({"ok": False, "error": "missing target"}), 400

    dev = q("SELECT id FROM device WHERE domain='exhibition' AND code=%s", (target,), one=True)
    if not dev:
        ex("""INSERT INTO device (domain, code, name, host, role, location, sort_order, source)
              VALUES ('exhibition', %s, %s, %s, '展厅大屏', '', 900, 'auto')""",
           (target, data.get("name") or target, data.get("host") or ""))
        dev = q("SELECT id FROM device WHERE domain='exhibition' AND code=%s", (target,), one=True)
    elif (data.get("host") or "").strip():
        # 屏幕的 IP 随上报持续校正（VNC 直连依赖该字段）
        ex("UPDATE device SET host=%s WHERE id=%s AND domain='exhibition'",
           (data["host"].strip(), dev["id"]))
    did = dev["id"]

    # 采集机推送「这块屏监控什么」→ 存 watch_json，
    # 供「设备管理」页展示各屏的监控内容（黑屏/崩溃/变化/滑动测试…）。
    watch = data.get("watch")
    if isinstance(watch, dict) and watch:
        ex("UPDATE device SET watch_json=%s WHERE id=%s",
           (json.dumps(watch, ensure_ascii=False), did))

    saved = []
    for fs in request.files.getlist("files"):
        fn = (fs.filename or "").replace("\\", "/").lstrip("/")
        if ".." in fn:
            continue
        dst = os.path.join(SHOTS_ROOT, fn)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        fs.save(dst)
        size = os.path.getsize(dst)
        kind = "anomaly" if os.path.basename(fn).startswith("screen") else "overview"
        ex("""INSERT INTO screenshot (device_id, domain, kind, rel_path, size_bytes, captured_at)
              VALUES (%s,'exhibition',%s,%s,%s,%s)
              ON DUPLICATE KEY UPDATE size_bytes=VALUES(size_bytes), captured_at=VALUES(captured_at)""",
           (did, kind, fn, size, when))
        saved.append(fn)

    screens = data.get("screens") or []
    bad = [s for s in screens if (s.get("status") or "ok") not in ("ok",)]
    status = "ok" if not bad else ("bad" if any(s.get("status") in ("blank", "crash", "no_page", "capture_fail")
                                                for s in bad) else "warn")
    metrics = {f"屏{s.get('index')}": s.get("status") for s in screens[:8]}
    raw_text = (f"{len(screens)} 屏，{len(bad)} 处异常" if bad else f"{len(screens)} 屏全部正常")
    # 人工确认（钉钉）有效期内：即使上报仍显示异常，也保持「已确认」状态
    ack_active = False
    ack = q("""SELECT device_id, kinds, by_user, ack_until FROM device_ack
               WHERE device_id=%s AND ack_until IS NOT NULL AND ack_until > NOW()""", (did,), one=True)
    if ack:
        ack_active = True
    elif q("SELECT device_id FROM device_ack WHERE device_id=%s", (did,), one=True):
        ex("DELETE FROM device_ack WHERE device_id=%s", (did,))    # 已过期：恢复正常判定
    if ack_active:
        if status == "ok":
            # 真的恢复正常了 → 结束人工确认状态
            ex("DELETE FROM device_ack WHERE device_id=%s", (did,))
            ack_active = False
        else:
            ex("UPDATE device_ack SET raw_status=%s, raw_text=%s WHERE device_id=%s",
               (status, raw_text[:255], did))
            status = "acked"
            raw_text = ("人工确认无异常（%s，%s）｜最近上报：%s"
                        % (ack["kinds"] or "已确认", ack["ack_until"].strftime("%m-%d %H:%M"), raw_text))
    ex("""INSERT INTO device_status (device_id, status, status_text, metrics_json, last_seen)
          VALUES (%s,%s,%s,%s,%s)
          ON DUPLICATE KEY UPDATE status=VALUES(status), status_text=VALUES(status_text),
          metrics_json=VALUES(metrics_json), last_seen=VALUES(last_seen)""",
       (did, status, raw_text, json.dumps(metrics, ensure_ascii=False), when))

    for s in ([] if ack_active else bad):
        title = f"屏{s.get('index')} {(s.get('status_label') or s.get('status'))}"
        kind = s.get("status") or "anomaly"
        level = "critical" if kind in ("blank", "crash", "no_page") else "warning"
        idx = s.get("index")
        # 去重按「设备 + 异常类型 + 屏号」判断，而不是按 title 全文：
        # title 里含实测数值（如「边缘密度 0.02241」每轮微变成 0.02242），
        # 用全文比对会让同一次故障被反复插入成多条告警（网页上出现两条几乎一样的）。
        # kind + 屏号 才是稳定标识；数值变化只更新已有记录，不新增。
        dups = q("""SELECT id FROM alert_event
                     WHERE device_id=%s AND kind=%s AND status='firing'
                       AND title LIKE %s
                     ORDER BY id DESC""",
                  (did, kind, "屏%s %%" % idx))
        if dups:
            # 同一条持续告警：只刷新标题/详情里的实时数值，不新增记录
            keep = dups[0]["id"]
            ex("UPDATE alert_event SET title=%s, detail=%s, level=%s WHERE id=%s",
               (title, (s.get("detail") or "")[:800], level, keep))
            # 合并历史遗留的重复行（同设备+同类型+同屏号的多条 firing）
            for extra in dups[1:]:
                ex("UPDATE alert_event SET status='resolved', resolved_at=%s WHERE id=%s",
                   (when, extra["id"]))
                print("[exhibition] 合并重复告警：%s 屏%s %s，#%d 并入 #%d"
                      % (target, idx, kind, extra["id"], keep), flush=True)
        else:
            ex("""INSERT INTO alert_event (device_id, domain, level, kind, title, detail, status, started_at)
                  VALUES (%s,'exhibition',%s,%s,%s,%s,'firing',%s)""",
               (did, level, kind, title, (s.get("detail") or "")[:800], when))
    if not bad:
        # 画面已恢复：firing 和 acked 都要收尾为 resolved。
        # 只处理 firing 的话，被钉钉确认过的告警（status='acked'）会永久
        # 停在"已确认"，即使画面早已正常也不会消失（2026-11-23 踩过）。
        ex("""UPDATE alert_event SET status='resolved', resolved_at=%s
              WHERE device_id=%s AND status IN ('firing','acked')""", (when, did))
    elif not ack_active:
        # 同屏异常**类型**变化时（如 low_content → blank），上一条要收尾，
        # 否则会留下一条永远不恢复的幽灵告警。
        current = {(s.get("status") or "anomaly", int(s.get("index") or 0)) for s in bad}
        for r in q("""SELECT id, kind, title FROM alert_event
                      WHERE device_id=%s AND domain='exhibition' AND status='firing'""",
                   (did,)):
            m = re.match(r"^屏(\d+)\s", r.get("title") or "")
            if not m:
                continue
            if (r.get("kind"), int(m.group(1))) not in current:
                ex("UPDATE alert_event SET status='resolved', resolved_at=%s WHERE id=%s",
                   (when, r["id"]))
                print("[exhibition] 异常类型变化，收尾旧告警 #%s（%s %s）"
                      % (r["id"], r.get("kind"), (r.get("title") or "")[:24]), flush=True)

    ex("""INSERT INTO collect_run (source, started_at, finished_at, ok, devices, errors, note)
          VALUES ('exhibition', %s, %s, 1, %s, %s, %s)""",
       (when, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), len(screens), len(bad), f"来自 {target}"))
    return jsonify({"ok": True, "device_id": did, "saved_files": saved, "status": status})


# ==================== 钉钉 OA 审批 → MAC 登记 + 交换机配置 ====================
# 回调入口：钉钉审批事件（bpms_instance_change / bpms_task_change）推送到此，
# 验签/解密后立即返回 success，实际办理动作在后台线程执行（避免回调超时重试）。
try:
    import mon_oa as _oa_mod
except Exception:                                            # noqa: BLE001
    _oa_mod = None


@app.route("/oa/dingtalk/callback", methods=["POST"])
def oa_dingtalk_callback():
    """钉钉审批事件回调（无需登录）。"""
    if _oa_mod is None:
        return '{"msg":"success"}', 200
    try:
        raw = request.get_data(cache=False) or b""
        hdrs = {k: v for k, v in request.headers.items()}
        args = request.args.to_dict()
        st, body = _oa_mod.handle_callback(raw, hdrs, args)
    except Exception as e:                                    # noqa: BLE001
        try:
            _audit("oa_cb_fail", "dingtalk",
                   "%s: %s" % (type(e).__name__, str(e)[:300]), False)
        except Exception:
            pass
        return '{"msg":"success"}', 200
    return json.dumps(body, ensure_ascii=False), st, {"Content-Type": "application/json"}


@app.route("/oa")
@login_required
def oa_view():
    """钉钉 OA 审批自动办理记录（含交换机配置是否成功）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    if _oa_mod is None:
        return page("OA 审批办理", "<h2>OA 审批办理</h2>"
                    "<div class='card bad'>mon_oa 模块未加载，请检查 /opt/mon-platform/mon_oa.py</div>",
                    "oa")
    rows = _oa_mod.q("SELECT * FROM oa_task ORDER BY id DESC LIMIT 300")
    maps = _oa_mod.q("SELECT * FROM oa_template_map ORDER BY id DESC")
    oa_cfg = (FILE_CFG.get("dingtalk_oa") or {})
    setup = []
    if not oa_cfg.get("client_id"):
        setup.append("未配置 <code>dingtalk_oa.client_id / client_secret</code>")
    if not oa_cfg.get("aes_key"):
        setup.append("事件订阅为<b>明文模式</b>（未配 aes_key）；如需加密模式请在钉钉后台选加密模式"
                     "并把 EncodingAESKey 填入 <code>dingtalk_oa.aes_key</code>、token 填入 "
                     "<code>dingtalk_oa.token</code>")
    warn = ""
    if setup:
        warn = ("<div class='hintbox'>⚠️ 尚未完成接入：" + "；".join(setup) +
                "。钉钉后台步骤见「钉钉 OA 接入说明」。</div>")

    def pill(st):
        return {"success": "<span class='pill ok'>✅ 已办理</span>",
                "failed": "<span class='pill bad'>❌ 失败</span>",
                "skipped": "<span class='pill unk'>⏭ 已跳过</span>",
                "pending": "<span class='pill warn'>⏳ 处理中</span>"}.get(st, st)

    act_cn = {"add": "新增", "edit": "修改", "del": "删除"}
    trs = ""
    for r in rows:
        sw = (r.get("sw_text") or "")
        sw_short = (sw[:160] + "…") if len(sw) > 160 else (sw or "-")
        trs += ("<tr><td>%s</td><td>%s</td><td>%s</td><td class='mono'>%s</td>"
                "<td>%s</td><td>%s / %s</td><td>%s</td><td>%s</td>"
                "<td class='muted' style='font-size:11px'>%s</td><td class='act'>%s</td></tr>"
                % (_e(r.get("created_at")), _e(r.get("template_name") or r.get("title") or "-"),
                   pill(r.get("status")), _e(r.get("mac_fmt") or "-"),
                   act_cn.get(r.get("action"), r.get("action") or "-"),
                   _e(r.get("name") or "-"), _e(r.get("dept") or "-"),
                   _e(r.get("region") or "-"), _e(r.get("vlan") or "-"),
                   _e(sw_short),
                   ('<a class="btn-sm" href="/oa/task/%s">详情</a>' % r["id"])))
    mp = ""
    for m in maps:
        mp += ("<tr><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
               "<td>%s</td><td>%s</td></tr>"
               % (_e(m.get("process_code") or "-"), _e(m.get("template_name") or "-"),
                  _e(m.get("title_key") or "-"),
                  act_cn.get(m.get("action"), m.get("action")),
                  _e(m.get("trigger_type")), "启用" if m.get("enabled") else "停用"))
    body = ("<h2>📨 钉钉 OA 审批自动办理</h2>" + warn +
            "<div class='hintbox'>流程：钉钉审批（研发管理·个人设备网络接入申请 / 人事管理·离职申请）"
            "到达指定节点 → 平台自动登记或删除 MAC → 联动下发交换机 mac-vlan 配置 → "
            "结果回写本页（<b>交换机配置是否成功</b>）并回写钉钉审批单评论。</div>"
            "<table><thead><tr><th>时间</th><th>模板</th><th>状态</th><th>MAC</th>"
            "<th>动作</th><th>使用人</th><th>部门</th><th>区域</th><th>VLAN</th>"
            "<th>交换机配置</th><th>操作</th></tr></thead><tbody>"
            + (trs or "<tr><td colspan='11' class='muted'>暂无记录</td></tr>")
            + "</tbody></table>"
            "<h3>模板映射</h3>"
            "<div class='muted' style='font-size:12px;margin-bottom:8px'>留空则按表单字段名自动识别、"
            "按模板名关键词自动判定动作。processCode 从钉钉「审批」后台模板详情复制。</div>"
            "<table><thead><tr><th>processCode</th><th>模板名</th><th>标题关键词</th>"
            "<th>动作</th><th>触发</th><th>状态</th></tr></thead><tbody>"
            + (mp or "<tr><td colspan='6' class='muted'>暂无映射（使用自动识别）</td></tr>")
            + "</tbody></table>"
            "<p><a class='btn' href='/oa/templates'>配置模板映射</a> "
            "<a class='btn' href='/oa/offboard'>离职账号注销</a> "
            "<a class='btn' href='/oa/setup'>钉钉 OA 接入说明</a></p>")
    return page("OA 审批办理", body, "oa")


@app.route("/oa/task/<int:tid>")
@login_required
def oa_task_detail(tid):
    """单条审批办理详情（完整交换机下发明细）。"""
    if not can_read("switch"):
        abort(403)
    if _oa_mod is None:
        abort(404)
    r = _oa_mod.q("SELECT * FROM oa_task WHERE id=%s", (tid,), one=True)
    if not r:
        abort(404)
    rows = "".join(
        "<tr><td style='width:26%%'>%s</td><td class='mono'>%s</td></tr>"
        % (_e(k), _e(str(r.get(k) if r.get(k) is not None else "")[:4000]))
        for k in ("id", "process_instance_id", "process_code", "template_name", "title",
                  "event_type", "staff_id", "staff_name", "action", "mac", "mac_fmt",
                  "name", "dept", "post", "dev_type", "region", "vlan", "note",
                  "status", "sw_ok", "sw_text", "result_text", "created_at", "updated_at"))
    retry = ""
    if can_write("switch"):
        retry = ('<form method="post" action="/oa/retry/%s" style="display:inline" '
                 'onsubmit="return confirm(&quot;确认重新办理该审批？&quot;)">'
                 '<button class="btn-sm" type="submit">重新办理</button></form>' % r["id"])
    # 离职注销动作链明细
    chain_html = ""
    try:
        steps = _oa_mod.q("SELECT * FROM oa_chain_step WHERE task_id=%s ORDER BY id", (tid,))
    except Exception:
        steps = []
    if steps:
        mark = {"success": "<span class='pill ok'>✅ 成功</span>",
                "failed": "<span class='pill bad'>❌ 失败</span>",
                "skipped": "<span class='pill warn'>⏭ 待人工</span>",
                "notfound": "<span class='pill unk'>－ 无记录</span>",
                "pending": "<span class='pill warn'>⏳ 待执行</span>"}
        st_rows = ""
        for s in steps:
            d = (s.get("detail") or "").replace("\n", "<br>")
            st_rows += ("<tr><td style='width:26%%'>%s</td><td>%s</td>"
                        "<td class='muted' style='font-size:11px'>%s</td></tr>"
                        % (_e(s.get("step_name")), mark.get(s.get("status"), s.get("status")), d))
        chain_html = ("<h3>离职注销动作链</h3>"
                      "<table><thead><tr><th style='width:26%%'>动作</th><th style='width:14%%'>结果</th>"
                      "<th>说明</th></tr></thead><tbody>%s</tbody></table>" % st_rows)
    body = ("<h2>OA 审批办理详情 #%s</h2>"
            "<p><a class='btn-sm' href='/oa'>← 返回列表</a> %s</p>"
            "<table class='kv'><tbody>%s</tbody></table>%s"
            "<p><a class='btn-sm' href='https://aflow.dingtalk.com/dingtalk/mobile/homepage.htm'>"
            "在钉钉中查看该审批</a></p>" % (r["id"], retry, rows, chain_html))
    return page("OA 审批详情", body, "oa")


@app.route("/oa/retry/<int:tid>", methods=["POST"])
@login_required
def oa_retry(tid):
    """重新办理一条失败的审批。"""
    if not can_write("switch"):
        abort(403)
    if _oa_mod is None:
        abort(404)
    r = _oa_mod.q("SELECT * FROM oa_task WHERE id=%s", (tid,), one=True)
    if not r:
        abort(404)
    try:
        raw = json.loads(r.get("raw_json") or "{}")
    except Exception:
        raw = {}
    if raw:
        _oa_mod.process_event(raw)
    flash("已重新提交办理，请稍后刷新查看结果")
    return redirect(url_for("oa_view"))


@app.route("/oa/offboard")
@login_required
def oa_offboard():
    """离职注销动作链：逐动作展示执行结果（做了什么、成功还是失败、哪些待人工）。"""
    if not can_read("switch"):
        flash("该页面需要交换机权限（只读或可修改）")
        return redirect(url_for("home"))
    if _oa_mod is None:
        return page("离职账号注销", "<h2>离职账号注销</h2>"
                    "<div class='card bad'>mon_oa 模块未加载</div>", "oa")
    tasks = _oa_mod.q("""SELECT * FROM oa_task WHERE action='offboard'
                         ORDER BY id DESC LIMIT 200""")
    steps = _oa_mod.q("""SELECT * FROM oa_chain_step
                          ORDER BY id DESC LIMIT 2000""")
    by_task = {}
    for s in steps:
        by_task.setdefault(s.get("task_id"), []).append(s)

    mark = {"success": "<span class='pill ok'>✅ 成功</span>",
            "failed": "<span class='pill bad'>❌ 失败</span>",
            "skipped": "<span class='pill warn'>⏭ 待人工</span>",
            "notfound": "<span class='pill unk'>－ 无记录</span>",
            "pending": "<span class='pill warn'>⏳ 待执行</span>"}

    def step_rows(tid):
        out = ""
        for s in by_task.get(tid, []):
            d = (s.get("detail") or "").replace("\n", "<br>")
            out += ("<tr><td>%s</td><td>%s</td><td class='muted' style='font-size:11px'>%s</td></tr>"
                    % (_e(s.get("step_name")), mark.get(s.get("status"), s.get("status")), d))
        return out or "<tr><td colspan=3 class='muted'>无动作明细</td></tr>"

    trs = ""
    n_all = n_ok = n_fail = n_pending = 0
    for t in tasks:
        ss = by_task.get(t["id"], [])
        n_all += len(ss)
        n_ok += sum(1 for s in ss if s.get("status") == "success")
        n_fail += sum(1 for s in ss if s.get("status") == "failed")
        n_pending += sum(1 for s in ss if s.get("status") in ("skipped", "notfound", "pending"))
        st_pill = {"success": "<span class='pill ok'>✅ 已办理</span>",
                   "failed": "<span class='pill bad'>❌ 失败</span>",
                   "skipped": "<span class='pill unk'>⏭ 已跳过</span>"}.get(t.get("status"), t.get("status"))
        trs += ("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td class='muted'>%d 项动作 · 成功 %d · 失败 %d · 待人工 %d</td>"
                "<td class='act'><a class='btn-sm' href='/oa/task/%s'>详情</a></td></tr>"
                % (_e(t.get("created_at")), _e(t.get("title") or t.get("template_name") or "-"),
                   _e(t.get("name") or "-"), st_pill,
                   len(ss), sum(1 for s in ss if s.get("status") == "success"),
                   sum(1 for s in ss if s.get("status") == "failed"),
                   sum(1 for s in ss if s.get("status") in ("skipped", "notfound", "pending")),
                   t["id"]))

    # 动作链配置（哪些已接入、哪些待人工）
    chain_cfg = _oa_mod.q("SELECT * FROM oa_template_map WHERE chain_enabled=1 ORDER BY id DESC")
    cfg_trs = ""
    for c in chain_cfg:
        keys = [k.strip() for k in (c.get("action_chain") or "").split(",") if k.strip()]
        names = []
        for k in keys:
            nm = None
            for stp, snm, wired in _oa_mod.CHAIN_STEPS:
                if stp == k:
                    nm = (snm, wired)
                    break
            if nm:
                names.append("%s %s" % (snm, ("✅" if nm[1] else "⏭ 待接入")))
        cfg_trs += ("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                    % (_e(c.get("template_name")), _e(c.get("title_key")),
                       _e(c.get("node_name") or "-"), _e(c.get("approver") or "-"),
                       "、".join(names) or "-"))

    body = ("<h2>离职账号注销</h2>"
            "<div class='hintbox'>触发条件：钉钉审批 <b>离职交接</b> 流程中，"
            "<b>运维账号注销</b> 节点由 <b>指定审批人</b> 点击通过（节点级触发，"
            "由平台拉取审批实例的任务列表精确匹配节点名与审批人）。<br>"
            "<b>注销对象 = 该审批单的申请人</b>（即离职交接单的发起人），"
            "而不是「工作交接人」或审批人本人。<br>"
            "动作链会自动删除该申请人的全部 MAC 登记并撤销交换机/AC 配置；"
            "其余下游系统（腾讯云 / Jumpserver / VPN / 加密软件）尚未接入自动接口，"
            "会明确标记为<b>待人工</b>，不会伪装成成功。</div>"
            "<div class='card'><div class='sub'>动作链配置</div>"
            "<table><thead><tr><th>模板</th><th>标题关键词</th><th>节点</th>"
            "<th>审批人</th><th>动作</th></tr></thead><tbody>%s</tbody></table></div>"
            "<div class='card'><div class='sub'>执行统计</div>"
            "<p>共 %d 个动作：成功 <b>%d</b> · 失败 <b style='color:#c00'>%d</b> · "
            "待人工 <b>%d</b></p></div>"
            "<div class='card'><div class='sub'>离职注销记录</div>"
            "<table><thead><tr><th style='width:14%%'>时间</th><th style='width:26%%'>审批</th>"
            "<th style='width:12%%'>申请人</th><th style='width:10%%'>状态</th>"
            "<th>动作明细</th><th style='width:8%%'>操作</th></tr></thead><tbody>%s</tbody></table></div>"
            % (cfg_trs, n_all, n_ok, n_fail, n_pending,
               trs or "<tr><td colspan=6 class='muted'>暂无离职注销记录</td></tr>"))
    return page("离职账号注销", body, "oa")


@app.route("/oa/templates", methods=["GET", "POST"])
@login_required
def oa_templates():
    """模板映射配置：processCode → 动作/触发条件/表单字段。"""
    if not can_write("switch"):
        abort(403)
    if _oa_mod is None:
        abort(404)
    if request.method == "POST":
        pc = (request.form.get("process_code") or "").strip()
        if not pc:
            flash("processCode 必填（钉钉「审批」后台模板详情可复制）", "error")
            return redirect(url_for("oa_templates"))
        ex("DELETE FROM oa_template_map WHERE process_code=%s", (pc,))
        ex("""INSERT INTO oa_template_map
              (process_code, title_key, template_name, action, trigger_type,
               mac_field, name_field, dept_field, post_field, dev_type_field,
               region_field, vlan_field, note_field, node_name, approver,
               action_chain, chain_enabled, enabled)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
           (pc,
            (request.form.get("title_key") or "").strip(),
            (request.form.get("template_name") or "").strip(),
            (request.form.get("action") or "add").strip(),
            (request.form.get("trigger_type") or "finish_agree").strip(),
            (request.form.get("mac_field") or "").strip(),
            (request.form.get("name_field") or "").strip(),
            (request.form.get("dept_field") or "").strip(),
            (request.form.get("post_field") or "").strip(),
            (request.form.get("dev_type_field") or "").strip(),
            (request.form.get("region_field") or "").strip(),
            (request.form.get("vlan_field") or "").strip(),
            (request.form.get("note_field") or "").strip(),
            (request.form.get("node_name") or "").strip(),
            (request.form.get("approver") or "").strip(),
            (request.form.get("action_chain") or "").strip(),
            1 if request.form.get("chain_enabled") else 0,
            1 if request.form.get("enabled") else 0))
        flash("已保存模板映射：%s" % pc)
        return redirect(url_for("oa_templates"))
    maps = _oa_mod.q("SELECT * FROM oa_template_map ORDER BY id DESC")
    opts = lambda a: "".join(
        '<option value="%s"%s>%s</option>' % (v, " selected" if v == a else "", n)
        for v, n in (("add", "新增登记"), ("edit", "修改登记"), ("del", "删除登记")))
    trig = lambda a: "".join(
        '<option value="%s"%s>%s</option>' % (v, " selected" if v == a else "", n)
        for v, n in (("finish_agree", "审批通过时（默认）"), ("finish", "审批结束时"),
                     ("start", "发起时"), ("any", "任意状态")))
    trs = ""
    for m in maps:
        chain_tag = ("<span class='pill warn'>离职注销</span>"
                     if int(m.get("chain_enabled") or 0) else "")
        # 审批人显示：姓名配置 → 同时显示解析到的钉钉 userId（便于核对是否登记正确）
        appr = str(m.get("approver") or "")
        appr_html = _e(appr) if appr else "-"
        if appr and not appr.isdigit():
            try:
                uids = sorted(_oa_mod._approver_userids(appr))
            except Exception:
                uids = []
            appr_html = ("%s<div class='muted' style='font-size:11px'>钉钉 userId：%s</div>"
                         % (_e(appr), _e(", ".join(uids)) if uids else "⚠ 未登记，无法匹配节点办理人"))
        trs += ("<tr><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%s</td><td>%s</td>"
                "<td class='act'><form method='post' action='/oa/templates/delete/%s' "
                "style='display:inline'><button class='btn-sm' type='submit'>删除</button></form>"
                "</td></tr>"
                % (_e(m.get("process_code")), _e(m.get("template_name") or "-"),
                   _e(m.get("title_key") or "-"),
                   {"add": "新增", "edit": "修改", "del": "删除"}.get(m.get("action"),
                                                                   m.get("action")),
                   _e(m.get("trigger_type")),
                   chain_tag + (" 节点：%s / %s" % (_e(m.get("node_name") or "-"), appr_html)
                                if m.get("node_name") else ""),
                   m["id"]))
    body = ("<h2>OA 模板映射配置</h2>"
            "<div class='hintbox'>留空字段=自动识别（按组件名关键词 + 值特征）。"
            "processCode 在钉钉「审批」→ 目标模板 → 详情里复制（形如 "
            "PROC-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx）。<br>"
            "<b>触发节点名 + 节点审批人</b>：用于「按审批节点触发」——"
            "平台会拉取审批实例的任务列表，精确匹配该节点由指定审批人点击通过后才执行。"
            "例：离职交接 → 节点「运维账号注销」→ 审批人「萧君」。<br>"
            "<b>离职注销动作链</b>：勾选启用后按动作链逐项执行并记录结果，"
            "未接入的下游系统标记为「待人工」。</div>"
            "<table><thead><tr><th>processCode</th><th>模板名</th><th>标题关键词</th>"
            "<th>动作</th><th>触发</th><th>节点级</th><th>操作</th></tr></thead><tbody>"
            + (trs or "<tr><td colspan='7' class='muted'>暂无映射</td></tr>")
            + "</tbody></table>"
            "<h3>新增 / 修改映射</h3>"
            "<form method='post' action='/oa/templates'><table class='kv'><tbody>"
            "<tr><td>processCode *</td><td><input name='process_code' placeholder='PROC-...'></td></tr>"
            "<tr><td>模板名</td><td><input name='template_name' placeholder='个人设备网络接入申请'></td></tr>"
            "<tr><td>标题关键词</td><td><input name='title_key' placeholder='个人设备网络接入'></td></tr>"
            "<tr><td>动作</td><td><select name='action'>%s</select></td></tr>"
            "<tr><td>触发时机</td><td><select name='trigger_type'>%s</select></td></tr>"
            "<tr><td>MAC 字段名</td><td><input name='mac_field' placeholder='MAC地址'></td></tr>"
            "<tr><td>使用人字段名</td><td><input name='name_field' placeholder='使用人'></td></tr>"
            "<tr><td>部门字段名</td><td><input name='dept_field'></td></tr>"
            "<tr><td>岗位字段名</td><td><input name='post_field'></td></tr>"
            "<tr><td>设备类型字段名</td><td><input name='dev_type_field'></td></tr>"
            "<tr><td>区域字段名</td><td><input name='region_field' placeholder='接入区域'></td></tr>"
            "<tr><td>VLAN 字段名</td><td><input name='vlan_field'></td></tr>"
            "<tr><td>备注字段名</td><td><input name='note_field'></td></tr>"
            "<tr><td>触发节点名</td><td><input name='node_name' placeholder='运维账号注销（留空=不按节点触发）'></td></tr>"
            "<tr><td>节点审批人</td><td><input name='approver' placeholder='Peter（平台账号名/显示名，或直接填钉钉userId；留空=该节点任何人通过即触发）'></td></tr>"
            "<tr><td>启用离职注销动作链</td><td><input type='checkbox' name='chain_enabled'></td></tr>"
            "<tr><td>动作链</td><td><input name='action_chain' placeholder='mac_registry,switch_mac,tencent_cloud,jumpserver,vpn,encrypt_software'></td></tr>"
            "<tr><td>启用</td><td><input type='checkbox' name='enabled' checked></td></tr>"
            "</tbody></table><p><button class='btn' type='submit'>保存映射</button></p></form>"
            "<p><a class='btn-sm' href='/oa'>← 返回办理记录</a> "
            "<a class='btn-sm' href='/oa/offboard'>离职账号注销</a></p>"
            % (opts("add"), trig("finish_agree")))
    return page("OA 模板映射", body, "oa")


@app.route("/oa/templates/delete/<int:mid>", methods=["POST"])
@login_required
def oa_templates_del(mid):
    if not can_write("switch"):
        abort(403)
    ex("DELETE FROM oa_template_map WHERE id=%s", (mid,))
    flash("已删除映射")
    return redirect(url_for("oa_templates"))


@app.route("/oa/setup")
@login_required
def oa_setup():
    """钉钉后台接入步骤（门户登录 + OA 审批事件订阅）。"""
    if not can_read("switch"):
        abort(403)
    oa_cfg = (FILE_CFG.get("dingtalk_oa") or {})
    dl_cfg = (FILE_CFG.get("dingtalk_login") or {})
    cb = "https://itops.example.com/oa/dingtalk/callback"
    # 只关心的两个审批模板（processCode 用于钉钉侧精确订阅）
    wl_pcs, wl_titles = ("", "")
    if _oa_mod is not None:
        try:
            _pcs, _tits = _oa_mod._allowlist()
            wl_pcs = sorted(_pcs)
            wl_titles = _tits
        except Exception:
            pass
    pc_net = "PROC-5983B25E-0C13-451B-BEB0-B52FD52EB6E2"   # 个人设备网络接入申请
    pc_off = "PROC-A7DEA5F9-E3F5-440B-9A68-550BA99992D9"   # 离职交接
    # ⚠ 订阅规则里的 processCode 已经是最终字符串，这里先拼好，
    #   避免在 body 的 % 格式化里再嵌一层 %s（会导致占位符个数对不上）。
    sub_rules = "<br>".join([
        "/v1.0/event/bpms_instance_change/processCode/" + pc_net + "/type/*",
        "/v1.0/event/bpms_task_change/processCode/" + pc_net + "/type/*",
        "/v1.0/event/bpms_instance_change/processCode/" + pc_off + "/type/*",
        "/v1.0/event/bpms_task_change/processCode/" + pc_off + "/type/*",
    ])
    body = ("<h2>钉钉 OA 接入说明</h2>"
            "<div class='hintbox'>所有配置均在钉钉开放平台完成（open-dev.dingtalk.com → "
            "开发者后台 → 应用），本平台侧已就绪。</div>"
            "<h3>一、门户「钉钉登录」</h3>"
            "<ol><li>应用 →「安全设置」→「重定向URL（回调域名）」→ 填 "
            "<code>https://itops.example.com/login/dingtalk/callback</code>"
            "<br><span class='muted'>⚠ 这个地址只用于<b>浏览器登录授权跳转</b>，"
            "与 OA 审批事件无关；OA 回调地址在下面「二」里单独配，不要填到这里。</span></li>"
            "<li>「权限管理」→ 个人权限 → 申请 <code>Contact.User.Read</code>（通讯录个人信息读）</li>"
            "<li>平台侧 <code>conf/config.json → dingtalk_login</code> 填 client_id/client_secret/"
            "redirect_uri（当前 client_id=<code>%s</code>，redirect_uri=<code>%s</code>）</li>"
            "<li>登录后按「显示名 = 钉钉昵称」自动绑定 mon_user 账号；账号权限在「系统管理 → "
            "账号管理」里逐模块配置（无权限/只读/可修改）</li></ol>"
            "<h3>二、OA 审批事件订阅</h3>"
            "<ol><li>应用 →「事件与回调」→「事件订阅」→ 订阅类型选「审批」→ 添加事件 "
            "<code>bpms_instance_change</code>（实例开始/结束）与 "
            "<code>bpms_task_change</code>（任务开始/结束/转交）</li>"
            "<li>请求地址填 <code>%s</code>（必须公网可达，钉钉会 POST 校验）</li>"
            "<li>推送方式选「HTTP 推送」，<b>加密模式</b>（推荐）：把 EncodingAESKey 填入 "
            "<code>dingtalk_oa.aes_key</code>、签名 token 填入 <code>dingtalk_oa.token</code>。"
            "若选明文模式，必须同时填 <code>dingtalk_oa.token</code>，否则回调只记录不执行"
            "（安全兜底，防伪造审批事件改交换机配置）</li></ol>"
            "<h3>三、只订阅需要的两个模板（强烈建议）</h3>"
            "<div class='hintbox'>不配「订阅设置」时，钉钉会把<b>所有</b>审批模板的事件都推过来"
            "（本企业实测 32 个模板、近 7 天 1000+ 条噪音），既浪费推送配额，"
            "又会在平台 <code>oa_task</code> 表堆几百条无关记录。<br>"
            "<b>配法</b>：事件订阅列表右侧「<b>订阅设置</b>」→ 按下面的规则新增，"
            "每条一行（<code>type</code> 用 <code>*</code> 表示该模板的所有阶段）：<br>"
            "<code>%s</code>"
            "<br><span class='muted'>含义：只订阅「个人设备网络接入申请」"
            "（processCode <code>%s</code>）与「离职交接」"
            "（processCode <code>%s</code>）这两个模板的实例/任务事件；"
            "其余 30 个模板（差旅费报销、请假、用印、福利费…）不再推送。"
            "改完点「保存」，钉钉会立刻生效（可能需要几秒）。</span></div>"
            "<h3>四、平台侧的双保险（已就绪）</h3>"
            "<ul><li>回调入口按 processCode 白名单过滤：非目标模板<b>直接丢弃</b>，"
            "不落库、不办理、不占线程</li>"
            "<li>白名单可在 <code>conf/config.json → dingtalk_oa</code> 调整："
            "<code>process_allowlist</code>（模板码）与 <code>title_allowlist</code>（标题关键词）；"
            "当前生效：<b>%s</b> / <b>%s</b></li>"
            "<li>「模板映射」里已填好两个模板的 processCode → 精确匹配优先于标题关键词</li></ul>"
            "<h3>五、当前平台侧配置</h3>"
            "<table class='kv'><tbody>"
            "<tr><td>dingtalk_oa.client_id</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_oa.aes_key</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_oa.token</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_login.client_id</td><td class='mono'>%s</td></tr>"
            "</tbody></table>"
            % (dl_cfg.get("client_id") or "-", dl_cfg.get("redirect_uri") or "-",
               cb,
               sub_rules, pc_net, pc_off,
               ", ".join(wl_pcs) or "-", "、".join(wl_titles) or "-",
               oa_cfg.get("client_id") or "(未配置)",
               (oa_cfg.get("aes_key") or "(未配置·明文模式)")[:12],
               ("(未配置)") if not oa_cfg.get("token") else "(已配置)",
               dl_cfg.get("client_id") or "-"))
    return page("钉钉 OA 接入说明", body, "oa")


if __name__ == "__main__":
    port = int(FILE_CFG.get("listen_port", 8080))
    os.makedirs(SHOTS_ROOT, exist_ok=True)
    app.run(host="203.0.113.0", port=port, threaded=True)
