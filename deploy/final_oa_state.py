import sys
sys.path.insert(0, "/opt/mon-platform")
import mon_oa as m

print("=== OA 表 ===")
print([list(r.values())[0] for r in m.q("SHOW TABLES LIKE %s", ("oa_%",))])
print("oa_task 记录数:", m.q("SELECT COUNT(*) AS c FROM oa_task", one=True)["c"])
print("oa_template_map 记录数:", m.q("SELECT COUNT(*) AS c FROM oa_template_map", one=True)["c"])
cfg = m._cfg()
print("dingtalk_oa.client_id:", cfg["dingtalk_oa"]["client_id"])
print("dingtalk_oa.aes_key:", (cfg["dingtalk_oa"].get("aes_key") or "(未配置·明文模式)"))
print("dingtalk_login.client_id:", cfg["dingtalk_login"]["client_id"])
print("dingtalk_login.redirect_uri:", cfg["dingtalk_login"]["redirect_uri"])
