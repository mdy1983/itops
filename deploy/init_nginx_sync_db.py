#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""平台侧初始化：Nginx 配置同步间隔 interval_nginx=360（6 小时），用平台 venv python 执行。"""
import json

import pymysql

cfg = json.load(open("/opt/mon-platform/conf/config.json", encoding="utf-8"))["database"]
k = pymysql.connect(host=cfg["host"], port=int(cfg.get("port", 3306)),
                    user=cfg["user"], password=cfg["password"],
                    database=cfg["database"], charset="utf8mb4")
u = k.cursor()
u.execute("""INSERT INTO app_config (k,v,grp,label)
             SELECT 'interval_nginx','360','interval','Nginx 配置同步间隔（分钟）'
             WHERE NOT EXISTS (SELECT 1 FROM app_config WHERE k='interval_nginx')""")
k.commit()
u.execute("SELECT k,v,grp,label FROM app_config WHERE k='interval_nginx'")
print("interval_nginx =", u.fetchone())
k.close()
