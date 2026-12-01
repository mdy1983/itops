#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""平台侧初始化：DNS 快照表 + interval_dns=360（用平台 venv python 执行）。"""
import json

import pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
k = pymysql.connect(host=cfg["host"], port=int(cfg.get("port", 3306)),
                    user=cfg["user"], password=cfg["password"],
                    database=cfg["database"], charset="utf8mb4")
u = k.cursor()
u.execute("""CREATE TABLE IF NOT EXISTS dns_snapshot (
    zone VARCHAR(128) NOT NULL PRIMARY KEY,
    records_json TEXT NOT NULL,
    record_count INT NOT NULL DEFAULT 0,
    synced_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='DNS 服务器 zone 记录快照'""")
u.execute("""INSERT INTO app_config (k,v,grp,label)
             SELECT 'interval_dns','360','interval','DNS 同步间隔（分钟）'
             WHERE NOT EXISTS (SELECT 1 FROM app_config WHERE k='interval_dns')""")
k.commit()
u.execute("SELECT k,v,grp,label FROM app_config WHERE k='interval_dns'")
print("interval_dns =", u.fetchone())
u.execute("SHOW TABLES LIKE 'dns_snapshot'")
print("dns_snapshot 表 =", u.fetchone())
k.close()
