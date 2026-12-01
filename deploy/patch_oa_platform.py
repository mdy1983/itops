"""平台侧补丁：新增钉钉 OA 审批回调 + 办理记录页 + 模板映射页 + 导航入口。"""
import ast
import os
import shutil
import sys
import time

ROOT = os.environ.get("OAPATCH_ROOT", "/opt/mon-platform")
APP = os.path.join(ROOT, "app.py")
STAMP = int(time.time())

NAV_OLD = ('class="{{ \'on\' if page==\'mac\' }}">MAC 地址登记</a></div></details>')
NAV_NEW = ('class="{{ \'on\' if page==\'mac\' }}">MAC 地址登记</a>'
           '<a href="/oa" class="{{ \'on\' if page==\'oa\' }}">OA 审批办理</a>'
           '</div></details>')

SUM_OLD = "page in ('switch','arp','topo','vlan','mac')"
SUM_NEW = "page in ('switch','arp','topo','vlan','mac','oa')"

TAIL_OLD = '''if __name__ == "__main__":
    port = int(FILE_CFG.get("listen_port", 8080))'''

BLOCK = '''# ==================== 钉钉 OA 审批 → MAC 登记 + 交换机配置 ====================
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
                "<td>%s</td><td>%s / %s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td class='muted' style='font-size:11.5px'>%s</td><td class='act'>%s</td></tr>"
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
    body = ("<h2>OA 审批办理详情 #%s</h2>"
            "<p><a class='btn-sm' href='/oa'>← 返回列表</a> %s</p>"
            "<table class='kv'><tbody>%s</tbody></table>"
            "<p><a class='btn-sm' href='https://aflow.dingtalk.com/dingtalk/mobile/homepage.htm'>"
            "在钉钉中查看该审批</a></p>" % (r["id"], retry, rows))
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
               region_field, vlan_field, note_field, enabled)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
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
        trs += ("<tr><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%s</td><td class='act'><form method='post' action='/oa/templates/delete/%s' "
                "style='display:inline'><button class='btn-sm' type='submit'>删除</button></form>"
                "</td></tr>"
                % (_e(m.get("process_code")), _e(m.get("template_name") or "-"),
                   _e(m.get("title_key") or "-"),
                   {"add": "新增", "edit": "修改", "del": "删除"}.get(m.get("action"),
                                                                   m.get("action")),
                   _e(m.get("trigger_type")), m["id"]))
    body = ("<h2>OA 模板映射配置</h2>"
            "<div class='hintbox'>留空字段=自动识别（按组件名关键词 + 值特征）。"
            "processCode 在钉钉「审批」→ 目标模板 → 详情里复制（形如 "
            "PROC-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx）。</div>"
            "<table><thead><tr><th>processCode</th><th>模板名</th><th>标题关键词</th>"
            "<th>动作</th><th>触发</th><th>操作</th></tr></thead><tbody>"
            + (trs or "<tr><td colspan='6' class='muted'>暂无映射</td></tr>")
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
            "<tr><td>启用</td><td><input type='checkbox' name='enabled' checked></td></tr>"
            "</tbody></table><p><button class='btn' type='submit'>保存映射</button></p></form>"
            "<p><a class='btn-sm' href='/oa'>← 返回办理记录</a></p>"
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
    body = ("<h2>钉钉 OA 接入说明</h2>"
            "<div class='hintbox'>所有配置均在钉钉开放平台完成（open-dev.dingtalk.com → "
            "开发者后台 → 应用），本平台侧已就绪。</div>"
            "<h3>一、门户「钉钉登录」</h3>"
            "<ol><li>应用 →「登录与分享」→ 添加回调地址 <code>%s</code></li>"
            "<li>「权限管理」→ 个人权限 → 申请 <code>Contact.User.Read</code>（通讯录个人信息读）</li>"
            "<li>平台侧 <code>conf/config.json → dingtalk_login</code> 填 client_id/client_secret/"
            "redirect_uri（当前 client_id=<code>%s</code>，redirect_uri=<code>%s</code>）</li>"
            "<li>登录后按「显示名 = 钉钉昵称」自动绑定 mon_user 账号；账号权限在「系统管理 → "
            "账号管理」里逐模块配置（无权限/只读/可修改）</li></ol>"
            "<h3>二、OA 审批事件订阅</h3>"
            "<ol><li>应用 →「事件与回调」→「事件订阅」→ 订阅类型选「审批」→ 添加事件 "
            "<code>bpms_instance_change</code>（实例开始/结束）</li>"
            "<li>请求地址填 <code>%s</code>（必须公网可达，钉钉会 POST 校验）</li>"
            "<li>推送方式选「HTTP 推送」；加密模式请把 EncodingAESKey 填入 "
            "<code>dingtalk_oa.aes_key</code>、签名 token 填入 <code>dingtalk_oa.token</code>"
            "（明文模式可留空）</li>"
            "<li>「钉钉 → 审批」→ 找到「个人设备网络接入申请」「离职申请」→ 复制 processCode → "
            "在「模板映射」里配好动作（新增/删除）</li></ol>"
            "<h3>三、当前平台侧配置</h3>"
            "<table class='kv'><tbody>"
            "<tr><td>dingtalk_oa.client_id</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_oa.aes_key</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_oa.token</td><td class='mono'>%s</td></tr>"
            "<tr><td>dingtalk_login.client_id</td><td class='mono'>%s</td></tr>"
            "</tbody></table>"
            % (dl_cfg.get("redirect_uri") or "-", dl_cfg.get("client_id") or "-",
               dl_cfg.get("redirect_uri") or "-", cb,
               oa_cfg.get("client_id") or "(未配置)",
               (oa_cfg.get("aes_key") or "(未配置·明文模式)")[:12],
               ("(未配置)") if not oa_cfg.get("token") else "(已配置)",
               dl_cfg.get("client_id") or "-"))
    return page("钉钉 OA 接入说明", body, "oa")


'''


def main():
    src = open(APP, encoding="utf-8").read()
    if "/oa/dingtalk/callback" in src:
        print("[SKIP] OA 路由已存在")
        return 0
    for label, old, new in (("导航入口", NAV_OLD, NAV_NEW),
                            ("导航高亮", SUM_OLD, SUM_NEW),
                            ("路由块", TAIL_OLD, BLOCK + TAIL_OLD)):
        cnt = src.count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s 锚点命中 %d 次（应为 1）" % (label, cnt))
        src = src.replace(old, new, 1)
        print("[OK] %s" % label)
    ast.parse(src)
    shutil.copy2(APP, APP + ".bak-oa-%d" % STAMP)
    print("[BAK] %s.bak-oa-%d" % (APP, STAMP))
    with open(APP, "w", encoding="utf-8") as f:
        f.write(src)
    ast.parse(open(APP, encoding="utf-8").read())
    print("[OK] app.py 已写入并复校")
    return 0


if __name__ == "__main__":
    sys.exit(main())
