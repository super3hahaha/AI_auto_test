#!/usr/bin/env python3
"""adbkit —— AI 自动化测试的"手和眼"：一层 ADB 封装。

执行大脑（Claude Code）通过调用本脚本的子命令来感知屏幕、操作设备、采集证据。
所有产物统一落到 evidence/<app>/<ver>/<run_id>/<case>/<serial>/<attempt>/ 下，供证据链引用
（run_id/attempt 见 docs/decisions.md #31；旧机器无 run_id 时退回纯日期段）。

配置：读 config/target.json（没有则读 config/target.example.json）。
用法示例：
    python3 tools/adbkit.py devices
    python3 tools/adbkit.py --case RG-NU-01 ui  ONB-01
    python3 tools/adbkit.py --case RG-NU-01 shot ONB-01
    python3 tools/adbkit.py tap 540 1200
    python3 tools/adbkit.py --case RG-NU-01 db  after-onboarding
    python3 tools/adbkit.py --case RG-NU-01 sp  after-onboarding
    python3 tools/adbkit.py --case RG-NU-01 logscan onboarding
    python3 tools/adbkit.py seed seeds/three-cycles.sql
"""
import argparse, csv, json, os, shutil, subprocess, sys, shlex, datetime, pathlib, re, time
import xml.etree.ElementTree as ET

from _appctx import REPO, LEDGER, DUMPCACHE, load_cfg, ledger_lock, probe_installed_version  # 多 App 路径解析
ROOT = REPO            # 下文用 ROOT 指仓库根处（config 创证 / evidence / .dumpcache / relative_to）保持不变
CACHE_ROOT = DUMPCACHE
CFG = load_cfg()       # 当前活跃 App 的 apps/<slug>/target.json（AITEST_APP / config/active.json 决定）
PKG = CFG["package"]
MAIN_ACTIVITY = CFG.get("main_activity", "")
DB = CFG.get("db_name", "")
SERIAL = ""  # 只认 --serial（多设备并行下没有"默认设备"；不传时留空，单设备在线场景下 adb 自动选中那台）
EVID_ROOT = ROOT / CFG.get("evidence_root", "evidence")
EVID_LEDGER = LEDGER / "evidence.csv"  # 采证即登记的账本（每次采集自动追加一行）；LEDGER=apps/<slug>/ledger
APP = CFG.get("app_slug") or CFG.get("app_name") or PKG.split(".")[-1]  # 证据目录用的简称，跟展示用 app_name 分开（见 gotchas.md）
DUMP_BACKEND = CFG.get("dump_backend", "shell")  # UI dump 后端：shell(默认,纯adb) / u2(uiautomator2,需装atx,整轮约快2倍)；--dump-backend 可覆盖
_VER = None

# 等待轮询期间「清障续期」的宽限：_find/cmd_shot 的等待循环里，每轮 sweep 真的点掉了广告/弹窗
# （不是没找到东西的空转，是规则库确认命中并点击过一次），就说明"目标控件还没出现"极可能是被这个
# 障碍挡住而不是路径本身错了——把等待预算续 SWEEP_WAIT_GRACE_S 秒，而不是让这几秒白白算进原来
# 那个固定 timeout 里。SWEEP_WAIT_MAX_EXTENDS 封顶续期次数，防止广告连续弹出时死等不退出——
# 封顶后仍未出现就如实报超时，不伪装成"一直在正常等待"。见 docs/decisions.md #57。
SWEEP_WAIT_GRACE_S = 6.0
SWEEP_WAIT_MAX_EXTENDS = 3


def today():
    return CFG.get("date") or datetime.date.today().strftime("%Y%m%d")


def run_seg():
    """证据目录的"执行批次"段：优先 config.run_id（格式 YYYYMMDD-HHMM，由 new_run 生成），
    为空则退回 today()（legacy 的纯日期，向后兼容——没跑过新版 new_run 的机器行为不变）。
    见 docs/decisions.md #31。"""
    return CFG.get("run_id") or today()


def app_version():
    """版本号：现查本机真实安装版本（dumpsys package），按进程缓存避免重复起 adb 子进程。
    target.json 不再存静态 app_version 字段——那只是注册时刻的快照，装的包随时可能换
    （升级/降级/重装），每次都该反映"这次真的在跑什么"。探测逻辑见 _appctx.probe_installed_version，
    与 run_flow.py 的证据链接拼接共用同一份实现。"""
    global _VER
    if _VER is None:
        _VER = probe_installed_version(PKG, SERIAL) or "unknown"
    return _VER


_WIRELESS_SERIAL_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$")
# 重连冷却窗（秒）：距上次重连尝试超过这个间隔才允许再试。CLI 子进程存活通常 <30s，行为等价于
# 旧的「每进程一次」；常驻进程（recorder_daemon）里则获得「每次掉线都能自愈」——企业 WiFi AP 漫游
# 是常态（gotchas 2026-08-04），一次额度撑不过一个录制会话。冷却窗仍防「普通非零退出被误判成
# 掉线后反复重连拖慢整轮」这个旧问题。
_RECONNECT_COOLDOWN = 30.0
_LAST_RECONNECT_TS = 0.0  # 上次重连尝试的 time.monotonic()；0 表示还没试过


def _is_wireless_serial(s):
    return bool(_WIRELESS_SERIAL_RE.match(s or ""))


def _looks_offline(text):
    """判断 adb 本身报的错是不是「设备掉线」类，而非远端命令的正常非零退出（如 grep 无匹配）。
    只认 adb 协议层的信号，不看命令语义——命令语义失败的 stderr 不会含这几个词。"""
    t = (text or "").lower()
    if "device offline" in t:
        return True
    if "adb: error: device" in t and "not found" in t:
        return True
    return False


def _try_reconnect_once():
    """无线设备疑似掉线时尝试 `adb connect` 重连（带冷却窗），成功才让调用方重试原命令。
    根因是企业 WiFi 下的 AP 漫游导致 TCP 长连接瞬断（见 docs/gotchas.md 2026-08-04 条目），
    不是本框架的并发资源争抢，所以这里只治「掉线后不会自愈」，不动执行编排。"""
    global _LAST_RECONNECT_TS
    now = time.monotonic()
    if not _is_wireless_serial(SERIAL):
        return False
    if _LAST_RECONNECT_TS and now - _LAST_RECONNECT_TS < _RECONNECT_COOLDOWN:
        return False
    _LAST_RECONNECT_TS = now
    print(f"[adb] {SERIAL} 疑似掉线，尝试 adb connect 重连…", file=sys.stderr)
    try:
        subprocess.run(["adb", "connect", SERIAL], capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(1.5)
    try:
        st = subprocess.run(["adb", "-s", SERIAL, "get-state"], capture_output=True, text=True, timeout=10)
        ok = st.returncode == 0 and st.stdout.strip() == "device"
    except subprocess.TimeoutExpired:
        ok = False
    print(f"[adb] {SERIAL} 重连{'成功，重试本条命令' if ok else '仍失败，按原错误返回'}", file=sys.stderr)
    return ok


def adb(*args, capture=False, stdout_file=None):
    """执行 adb 命令。SERIAL 非空时自动加 -s。
    命中「设备掉线」信号时自动重连一次并重试本条命令（一个进程内最多一次），见上文
    _try_reconnect_once；非掉线导致的非零退出（命令本身失败）按原样直接返回，不重试。"""
    cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + list(args)

    def _run():
        if stdout_file:
            with open(stdout_file, "wb") as f:
                return subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE)
        # errors="replace"：`adb logcat` 的原始输出不保证是合法 UTF-8（原生崩溃/第三方 SDK
        # 偶尔写入非法字节），text=True 默认严格解码，遇到这种字节会直接抛
        # UnicodeDecodeError 把调用方（如 cmd_logscan）整个进程炸掉——2026-08-19 真机复现：
        # UNLOCK-MIXCOUNT-01 看完广告后 App 状态其实正常，`logscan final` 却因为 logcat
        # 缓冲区里一段非法字节直接崩溃退出，脚本在 `LS=$(...)` 那行被 `set -e` 杀掉，
        # 连"本轮判定"都没打印就没了，看起来像脚本本身挂了。非法字节替换成 U+FFFD 即可，
        # logscan 只做关键字匹配，个别字符变问号不影响判定。
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace")

    r = _run()
    err = r.stderr
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    if r.returncode != 0 and _looks_offline(err) and _try_reconnect_once():
        r = _run()

    if not stdout_file and not capture:
        # 保持旧语义：capture=False 时调用方不取返回值里的文本，而是希望直接看到输出——
        # 这里改成先捕获（为了能检测掉线信号）再原样转发到本进程 stdout/stderr。
        if r.stdout:
            sys.stdout.write(r.stdout)
        if r.stderr:
            sys.stderr.write(r.stderr)
    return r


def shell(remote, capture=True):
    """adb shell '<remote>'，remote 作为单条命令交给设备 sh 执行。"""
    return adb("shell", remote, capture=capture)


def evid_dir(case, sub):
    # 证据按 应用/版本/执行批次(run_id)/用例 归档（版本为主轴，run_id 是同版本下的一次执行批次，
    # 由 new_run 生成，格式 YYYYMMDD-HHMM；未跑过新版 new_run 时 run_seg() 退回纯日期，兼容旧行为）；
    # SERIAL 非空时再按设备分一层 .../case/<serial>——多设备矩阵跑各存各的不撞，单设备省掉设备段；
    # 环境变量 ADBKIT_ATTEMPT 非空时再加一层 .../<serial>/<attempt>——同一台设备上同一 case 重跑
    # 各留一份画面不覆盖（attempt=执行开始 HHMMSS，由 run_flow / 主循环挂号处 export，一次执行内稳定；
    # 未设则不加这层，避免每条 shot 各取当前时刻把同一次执行的截图散进多个目录）。见 docs/decisions.md #31。
    # 用例ID 只放 case，serial/attempt 段由这里自动加，绝不掺进 --case
    # （否则 evidence.csv 的用例ID 列会被污染，跟 queue/board 对不上）。
    d = EVID_ROOT / _safe(APP) / _safe(app_version()) / _safe(run_seg()) / case
    if SERIAL:
        d = d / _safe(SERIAL)
    attempt = os.environ.get("ADBKIT_ATTEMPT", "").strip()
    if attempt:
        d = d / _safe(attempt)
    d = d / sub
    d.mkdir(parents=True, exist_ok=True)
    return d


def need_case(args):
    if not args.case:
        sys.exit("该命令需要 --case <用例ID>，证据要归到对应用例目录。")
    return args.case


def _append_evidence(case, step, etype, abs_path, assertion="", result=""):
    """采证即登记：把这次采集追加进 ledger/evidence.csv，默认标「过程留痕，仅本地」。
    不做同路径去重——同一 (用例ID, 文件路径) 同一天被多次重跑命中同一文件名时，直接在后面
    多加一行，不覆盖/跳过之前已登记的行（旧证据保持原样，新证据接在后面，见 decisions.md #23；
    历史多轮的筛选交给 doc_report.py 的 current_link 前缀过滤，不在写入这层做）。
    关键性不在这里判断：由人在判定环节用 case_result --evi 按文件路径升级为「关键，供报告用」。
    多设备并行安全：整段 read-modify-write 在 ledger_lock 内；「执行设备」列（行尾）记 SERIAL，
    矩阵跑时能按设备筛证据（路径里本来也有 serial 段，独立列是给云端 tab 筛/看的）。"""
    header = ["用例ID", "步骤", "证据类型", "文件/链接", "截图预览", "断言", "结果", "采集时间", "备注",
              "执行设备"]
    try:
        rel = str(pathlib.Path(abs_path).resolve().relative_to(ROOT))
    except ValueError:
        rel = str(abs_path)
    with ledger_lock():
        rows = list(csv.reader(open(EVID_LEDGER, encoding="utf-8"))) if EVID_LEDGER.exists() else []
        if not rows:
            rows = [header]
        if "执行设备" not in rows[0]:  # 旧账本就地补列（行尾，不动既有列位）
            rows[0].append("执行设备")
            for r in rows[1:]:
                while len(r) < len(rows[0]):
                    r.append("")
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        vals = {"用例ID": case, "步骤": step, "证据类型": etype, "文件/链接": rel,
                "截图预览": "过程留痕，仅本地", "断言": assertion, "结果": result,
                "采集时间": now, "备注": "自动登记", "执行设备": SERIAL}
        rows.append([_clean(vals.get(c, "")) for c in rows[0]])
        EVID_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        with open(EVID_LEDGER, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerows(rows)


# ---------- 子命令 ----------

def _ensure_awake():
    """执行前置：设备若息屏/锁屏（mWakefulness 非 Awake）则亮屏+滑动解锁，
    避免 launch 在锁屏状态下起不来（真机跑一段时间自动熄屏是常见坑）。
    无密码锁屏的滑动解锁足够；有密码锁屏这一下滑不开，仍会导致后续步骤失败，暂不处理。"""
    out = shell("dumpsys power", capture=True).stdout
    m = re.search(r"mWakefulness=(\w+)", out)
    if m and m.group(1) != "Awake":
        shell("input keyevent KEYCODE_WAKEUP")
        time.sleep(0.5)
        shell("input swipe 300 1000 300 500")
        time.sleep(0.5)


def cmd_devices(args):
    print(adb("devices", capture=True).stdout)


def cmd_launch(args):
    _ensure_awake()
    # 优先 am start 显式启动页（比 monkey 可靠）；无 main_activity 时回退 monkey
    if MAIN_ACTIVITY:
        print(shell(f"am start -n {PKG}/{MAIN_ACTIVITY}").stdout)
    else:
        print(shell(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1").stdout)


def cmd_reset(args):
    print(shell(f"pm clear {PKG}").stdout)
    print(f"[reset] 已清空 {PKG} 的数据。")
    _ensure_ascii_ime()


ADB_IME = "com.github.uiautomator/.AdbKeyboard"


def _ensure_ascii_ime():
    """把设备默认输入法固定切到 uiautomator2 自带的哑键盘 ADB_IME（无联想/拼音引擎）——
    根治 `input text` 被联想 IME 拦截改写成乱码的问题（见 docs/gotchas.md 2026-07-21/2026-08-04）。
    没走"把 Gboard 切到英文 subtype"这条路：2026-08-04 真机实测过 `settings put secure
    selected_input_method_subtype <en_US的hash>` 对 Gboard 读写都不生效，设置完立刻被冲掉
    （呼应 cmd_text 里那条"selected_input_method_subtype 恒为 -1"的旧观察）；换掉整个 IME
    才是唯一可靠的路子。优先走 uiautomator2 的 `set_fastinput_ime`（缺包会自动推装，已装直接
    `ime set` 切过去），u2 连不上时退化成纯 `adb shell ime set`（前提是设备已装这个键盘）。
    每次 reset 顺手保证一次，全程 best-effort——连不上/装不上只打印提示，不阻断 reset 本身，
    调用方（各 flow 脚本）该在真正打字的地方按需要另做校验（见 cmd_text 的 --assert-typed）。"""
    dev = _u2_device_soft()
    if dev is not None:
        try:
            dev.set_input_ime(True)
        except Exception as e:
            print(f"[reset] 输入法固化失败（u2 set_fastinput_ime 异常：{e}），如遇 input text 乱码见 docs/gotchas.md")
            return
    else:
        shell(f"ime set {ADB_IME}")
    cur = shell("settings get secure default_input_method", capture=True).stdout.strip()
    if cur == ADB_IME:
        print(f"[reset] 输入法已固定为哑键盘 {ADB_IME}（无联想引擎，input text 不再受拼音等 IME 干扰）")
    else:
        print(f"[reset] 输入法固化后校验不一致（当前={cur!r}），如遇 input text 乱码见 docs/gotchas.md")


def cmd_ui(args):
    """uiautomator dump → 拉 XML 到证据目录。这是大脑"看屏"的主要依据。
    默认顺手把这次 dump 也存进 .dumpcache/<step>（screen_id 默认取 step 名，--cache 可换个名字）——
    主循环探路阶段的每次 dump 因此自动预热缓存，以后这条路径固化成脚本时可直接 --from-cache 复用，
    不用固化那天再冷启动一次。
    --field <resource-id后缀>（可重复）：按 ET 解析直接取该控件的 text 属性，打印成
    `FIELD:<name>=<value>` 一行——供固化脚本拼断言用。控件没匹配到时 value 是哨兵值
    `<NOTFOUND>`，跟"匹配到了但 text 是空字符串"区分开，避免下游把两种不同语义都读成
    空值（2026-07-23 RING-SET-01 真机验证暴露：铃声字段显示为空时，分不清是"当前确实
    没设置"还是"没抓到"，遂加这个哨兵值）。2026-07-03 踩过坑：固化脚本原来是
    整份 XML 走 bash 管道 grep/sed/iconv 抠字段，播放中重绘偶发导致产出的字节在某些环节
    (推测是 shell 文本处理链路)劣化成非法 UTF-8，传到下一个 python 进程的 argv 变成 lone
    surrogate，写 evidence.csv 时 UnicodeEncodeError 直接崩脚本。给 --field 用 ET.parse
    在 Python 里直接把值取干净，绕开整条 shell 字节处理链路，从根上不让这类损坏有机会发生。"""
    case = need_case(args)
    step = args.name
    out = evid_dir(case, "ui") / f"{step}.xml"
    fields = getattr(args, "fields", None)
    values = {}
    found = {}
    # --field 时最多重 dump 3 次：偶发 UI 重绘中间态会让某个控件的 text 带 lone surrogate
    # （见 gotchas.md「选中音频进编辑器会自动播放…」），与其直接吃 _clean 兜底出来的 "??"
    # 占位断言，不如先重新 dump 一次，大概率下一帧画面已经稳定、能拿到真实值。
    attempts = 3 if fields else 1
    for attempt in range(attempts):
        _dump_xml_to(out)  # 按当前后端(shell/u2)dump 成 XML 落到证据目录，别绕过后端抽象
        if not fields:
            break
        try:
            nodes = list(_nodes_from(out)) if out.exists() else []
        except ET.ParseError as e:
            nodes = []
            print(f"[ui] XML 解析失败，--field 全部留空：{e}", file=sys.stderr)
        values = {}
        found = {}
        for want in fields:
            val = ""
            hit = False
            for n in nodes:
                rid = n.get("resource-id", "")
                if rid == want or rid.endswith("/" + want):
                    val = n.get("text", "")
                    hit = True
                    break
            values[want] = val
            found[want] = hit
        if not any(_is_dirty(v) for v in values.values()):
            break
        if attempt < attempts - 1:
            print(f"[ui] 第{attempt + 1}次 dump 抓到疑似渲染中间态（含非法字节），重新 dump 重试", file=sys.stderr)
    if out.exists():
        shutil.copyfile(out, _cache_path(args.cache_screen or step))
    if fields:
        for want in fields:
            # 控件没匹配到（screen/id 抓错、时序太早控件还没渲染）跟"匹配到了但 text 本来
            # 就是空字符串"是两种不同语义，不能都吐同一个空值——否则下游没法判断"真的没有
            # 这个信息"还是"没抓到"。找不到就吐 <NOTFOUND> 哨兵值，固化脚本按需分别处理。
            if found.get(want):
                print(f"FIELD:{want}={_clean(values.get(want, ''))}")
            else:
                print(f"FIELD:{want}=<NOTFOUND>")
    else:
        # 同时打印到 stdout，方便大脑直接读控件树
        print(out.read_text(errors="replace") if out.exists() else "[ui] dump 失败")
    print(f"\n[ui] 已保存 {out}", file=sys.stderr)


def cmd_shot(args):
    case = need_case(args)
    out = evid_dir(case, "screenshots") / f"{args.name}.png"

    # ---- 真实断言门控（可选）----
    # 历史坑：shot 只截图+登记，result 默认写死「通过」，含义其实是「脚本走到了这行」而非「断言成立」，
    # 广告全屏盖住首页也照样记「通过」（假阳性，见 gotchas.md）。给 shot 挂上真实检查：
    #   --assert-text：这些文案/描述(text 或 content-desc 子串)必须在屏——首页/结果页控件在＝界面真的露出；
    #   --assert-gone：这些标志不该在屏（如广告残留）。
    # 任一不满足→result 记「失败」（可 --assert-fail-result 改）并非 0 退出，让「通过」不再是无脑默认值。
    # 注意：WebView 插屏（AdMob Creative Preview）内容不进 uiautomator 树，--assert-gone 对它是盲区；
    # 靠 --assert-text 断言「首页控件必须在屏」才能兜住"被广告全屏盖住"这种情形（广告在上，首页控件就不在树里）。
    #
    # 断言轮询必须在截图之前跑完（2026-08-04 真机撞过）：轮询期间会自己插 sweep 清障，
    # 如果先截图再轮询，截图定格的是「轮询开始前」那一刻的屏幕，轮询清完障之后才判定的
    # 「通过」跟这张图对不上——报表上出现「结果通过、配图却是隐私弹窗+插屏广告」的自相矛盾。
    # 所以：先把断言轮询跑完（不需要截图，只读 uiautomator 树），最后再截一张，
    # 保证截图反映的就是判定那一刻的真实屏幕状态。
    result = getattr(args, "shot_result", "通过")
    want = getattr(args, "assert_text", None) or []
    gone = getattr(args, "assert_gone", None) or []
    fails = []
    if want or gone:
        timeout = getattr(args, "assert_timeout", 0.0) or 0.0
        start = time.monotonic()
        deadline = start + timeout
        extends = 0
        nodes, missing = [], list(want)
        while True:
            nodes = list(_dump_tree())
            missing = [v for v in want if not _present_any(nodes, v)]
            if not missing or timeout <= 0 or time.monotonic() >= deadline:
                break
            # 该出现的控件还没在屏，多半是被广告/权限/隐私同意弹窗挡住（2026-07-22 真机撞过
            # CMP 同意弹窗晚出现，固定短窗 sweep 一过就不再清障，死等到 assert-timeout 才判失败，
            # 见 gotchas.md DL-TT-01）——先插一轮轻量 sweep 试着点掉，清不掉就当正常慢加载继续等。
            # 2026-08-18 起：真点掉了东西就把倒计时续 SWEEP_WAIT_GRACE_S 秒（封顶
            # SWEEP_WAIT_MAX_EXTENDS 次），跟 _find 同一套逻辑，见 docs/decisions.md #57。
            if _sweep_loop(2, 0.4, 1, verbose=False) and extends < SWEEP_WAIT_MAX_EXTENDS:
                deadline += SWEEP_WAIT_GRACE_S
                extends += 1
            time.sleep(0.5)
        fails += [f"必须出现的控件未在屏：{v!r}" for v in missing]
        fails += [f"不该出现的标志仍在屏：{v!r}" for v in gone if _present_any(nodes, v)]
        if fails:
            result = getattr(args, "assert_fail_result", None) or "失败"

    shell("screencap -p /sdcard/_shot.png")
    adb("pull", "/sdcard/_shot.png", str(out))
    print(f"[shot] {out}")
    # 「dump 有没有喂给这条断言」是语义判断，只有写 note 的人自己知道，不按文件是否存在猜
    # （同名 ui/<step>.xml 存在也可能只是导航用的 dump，跟这条断言无关）——由调用方用
    # --used-dump 显式声明，合并登记一行（不拆两行）：证据类型用 + 连接，文件/链接列仍只放
    # 截图路径，XML 按约定路径（同用例目录 ui/ 子目录+同步骤名）能推出来，不重复登记。
    ui_dir = out.parent.parent / "ui"
    if getattr(args, "used_dump", False) and not ui_dir.exists():
        print(f"[shot] 警告：--used-dump 但 {ui_dir} 下没有任何 UI dump 文件，确认真的引用了 dump 数据吗？", file=sys.stderr)
    etype = "screenshots+UI XML" if getattr(args, "used_dump", False) else "screenshots"

    _append_evidence(case, args.name, etype, out, assertion=getattr(args, "note", "") or "",
                     result=result)  # note→断言列；result→结果列（默认「通过」，挂了断言则按检查真判）

    if fails:
        for f in fails:
            print(f"[shot] ✗ {f}", file=sys.stderr)
        sys.exit(f"[shot] {args.name} 断言不成立（已按「{result}」登记），共 {len(fails)} 项——"
                 f"截到图 ≠ 断言成立。")
    if want or gone:
        print(f"[shot] ✓ 断言成立（{len(want)} 项在屏 / {len(gone)} 项已消失）")


def cmd_tap(args):
    print(shell(f"input tap {args.x} {args.y}").stdout)


# ---------- 按选择器点击（坐标现算，跨分辨率复用）----------

_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _nodes_from(path):
    return ET.parse(path).getroot().iter("node")


def _is_dirty(s):
    """判断字符串是否带 lone surrogate（编不成 utf-8）——用来决定要不要重新 dump 重试。"""
    if not isinstance(s, str):
        return False
    try:
        s.encode("utf-8")
        return False
    except UnicodeEncodeError:
        return True


def _clean(s):
    """兜底清掉字符串里的 lone surrogate（无效字节经 surrogateescape 解码后的产物），
    防止写 evidence.csv/打印 FIELD 时 UnicodeEncodeError 崩掉整条固化脚本。2026-07-03
    实测过：MP3Cutter 选中音频进编辑器偶发 UI 重绘瞬间，uiautomator dump 抓到的某个
    文本控件会带无效字节（推测是动画切换帧时半个多字节字符被截断），--field/--used-dump
    这条链路本身没有编码问题，但源头数据本来就脏——只能在往外吐的地方兜底替换，不能假设
    "先让屏幕静止再 dump" 能百分百避免（已经这么做过，仍然复现）。"""
    if not isinstance(s, str):
        return s
    return s.encode("utf-8", "replace").decode("utf-8")


def _safe(s):
    """serial 可能含冒号/点等，转成安全文件名片段。"""
    return re.sub(r"[^A-Za-z0-9._-]", "_", s or "default")


def _scratch(name):
    """host 端临时文件按 serial 分开，避免多设备并行时互相覆盖。"""
    return f"/tmp/adbkit-{_safe(SERIAL)}-{name}"


def _cache_path(screen_id):
    """dump 复用缓存路径，按 应用/版本/设备 分槽，同槽同屏（见 decisions.md #9）。
    只要还是同一 App 版本 + 同一设备，缓存就可信——可以是同一次运行内紧邻的下一条命令用，
    也可以是今天探路种下、以后固化脚本再读；换版本/换设备会落到不同目录，天然不会读串。"""
    d = CACHE_ROOT / _safe(APP) / _safe(app_version()) / _safe(SERIAL)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_safe(screen_id)}.xml"


_U2_DEV = None


def _u2_device():
    """惰性连接 uiautomator2，进程内缓存。只有 DUMP_BACKEND=u2 时才会走到这里 import/连接——
    没装 u2 库或没初始化 atx 的机器，用默认 shell 后端完全不受影响。"""
    global _U2_DEV
    if _U2_DEV is None:
        try:
            # uiautomator2 依赖的 urllib3 在 import 时会打 NotOpenSSLWarning（LibreSSL 环境），
            # 每个 adbkit 子进程各刷一行、污染 run_flow 输出——import 时就地静音掉，与功能无关。
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                import uiautomator2 as u2
        except ImportError:
            sys.exit("[dump] dump_backend=u2 但未安装 uiautomator2：先 `pip install uiautomator2`，"
                     "或把 target.json 的 dump_backend 改回 shell（或加 --dump-backend shell）。")
        try:
            _U2_DEV = u2.connect(SERIAL) if SERIAL else u2.connect()
        except Exception as e:
            sys.exit(f"[dump] u2 连接设备失败（serial={SERIAL or '默认'}）：{e}。"
                     "设备在线吗？atx 常驻组件初始化过吗（选设备时 u2.connect 会自动装）？")
    return _U2_DEV


def _dump_tree(cache_screen=None):
    """dump 当前界面 UI 树并解析为节点迭代器（不落证据目录，纯用于定位）。
    两个后端由 DUMP_BACKEND 选（target.json 的 dump_backend / 全局 --dump-backend 覆盖，默认 shell）：
    - shell：`adb shell uiautomator dump` + pull，零设备端依赖；
    - u2：uiautomator2 `dump_hierarchy`，需设备装 atx 常驻组件，单次 dump 快约 4 倍（实测 ~118ms vs ~510ms）；
      但 dump 只占整轮耗时一部分，**端到端实测约快 2 倍**（同一轮回归 30min → 15min），对外文案按 2 倍讲。
    两者底层同为 UiAutomator 无障碍树，输出 XML 字段(text/content-desc/resource-id/bounds)与解析逻辑完全通用，
    切后端上层 _find/_match_nodes/sweep 等一律不用改；差别只在速度与设备端依赖。
    ⚠️ WebView 内容不进无障碍树这类盲区两个后端相同——换 u2 只提速、不会让 WebView 广告变得可见（见 gotchas.md）。
    cache_screen 给定时把这次 dump 存进 .dumpcache/<screen_id> 供紧接着的命令 --from-cache 复用。"""
    if DUMP_BACKEND == "u2":
        return _dump_tree_u2(cache_screen)
    return _dump_tree_shell(cache_screen)


def _dump_tree_shell(cache_screen=None):
    try:
        return _nodes_from(_dump_xml_shell(cache_screen))
    except ET.ParseError:
        sys.exit("[dump] UI 树解析失败（dump 可能为空或界面在动画中）。稍后重试或先 `ui` 观察。")


def _dump_xml_shell(cache_screen=None):
    """shell 后端 dump 一次 UI 树到 host 端临时文件，返回该路径（不解析）。
    _dump_tree_shell / _dump_root / _dump_xml_to 都走这里，别再各写一份 dump 调用——
    下面那套「null root node」重试+旧文件防陈旧的硬化只写在这一处（历史上 _dump_xml_to
    自己另起了一条裸 `uiautomator dump` 调用，绕过了全部硬化，2026-07-29 合并到本函数）。"""
    # 临时文件按 serial 隔离，支持多设备并行。
    dev = f"/sdcard/_sel_{_safe(SERIAL)}.xml"
    tmp = _scratch("sel.xml")
    if os.path.exists(tmp):
        os.remove(tmp)
    # 【2026-07-29 真机复现的严重坑】`uiautomator dump` 偶发返回
    # "ERROR: null root node returned by UiTestAutomationBridge."——这不是 dump 卡住/
    # 抛异常，是 returncode=0、失败信息只在 stderr 里，旧代码完全没检查这个调用的结果。
    # 更致命的是：dump 失败时设备上 {dev} 这个路径大概率还留着上一次成功 dump 的旧文件，
    # 紧接着的 `adb pull` 照样能把这份"旧快照"拉下来、文件非空，下面的存在性/非空检查
    # 完全看不出问题——上层 waitfor/assert-text/tapid 就会拿着几秒/几十秒前的界面状态
    # 去判断"现在"在不在屏，广告刚关那一下最容易踩中（真机复现：SPLIT-CORE-01 卡在
    # 首页断言死活不过，但截图明明看着首页干净、「音频分割」清晰可见——根因就是这里，
    # 断言用的是拉到的陈旧 dump，不是当下的真实画面）。
    # 【2026-07-29 修正：HOME 键自愈曾经的副作用是"踢走了根本没坏的前台 App"，
    # 修法不是去掉 HOME，是让按完 HOME 之后必须紧接着把 App 带回前台，不能把调用方
    # 晾在桌面上】最初复现时试过 adb kill-server/唤醒屏幕都没用，只有按一次 HOME 键
    # 能让下一次 dump 恢复正常，于是加了"重试到第3次仍失败就按 HOME"这一手；但
    # MERGE-FMT-01 真机排查发现，HOME 会把当下仍在正常运行、只是恰好被 uiautomator
    # 抽风 miss 掉无障碍树的前台 App 直接踢下桌面，且原来的代码按完 HOME 就完事、
    # 没有任何"回去"的动作——调用方（`waitfor`/`tapid` 等）后续所有判断都基于一个
    # 已经不在前台的 App，看起来就像"App 卡死/崩溃"（决定性验证：同样的操作，只要不
    # 触发这段 HOME 恢复、纯用不依赖 uiautomator 的 screencap 观察，App 全程正常渲染，
    # 连续 90 秒无异常）。
    # 现在的策略：仍保留 HOME 恢复手段（应对 SPLIT-CORE-01 那类真实卡住的 dump 服务），
    # 但按完 HOME 立刻 `am start` 把同一个 App 带回前台——HOME 只是把任务切到后台、
    # 不会杀掉进程/回退栈，紧接着重新 start 会把原有任务原样带回前台、恢复到 HOME 前
    # 那一屏，不是从头重启（同类恢复见 docs/gotchas.md RING-LIB-01「BACK 退到桌面→
    # launch 重进后正常进详情页」，已真机验证过任务回退栈不会丢）。同时把原地重试的
    # 次数和间隔也拉长，减少真正要触发 HOME 这一步的概率。
    last_err = ""
    ATTEMPTS = 6
    HOME_RECOVER_AT = 3  # 第 4 次（0-indexed=3）仍失败才动用 HOME+带回前台，不要一失败就按
    for attempt in range(ATTEMPTS):
        shell(f"rm -f {dev}")
        r = shell(f"uiautomator dump {dev}")
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        if "ERROR" not in out and "null root node" not in out:
            break
        last_err = out or f"exit={r.returncode}"
        if attempt == HOME_RECOVER_AT:
            adb("shell", "input keyevent KEYCODE_HOME")
            time.sleep(0.5)
            if MAIN_ACTIVITY:
                shell(f"am start -n {PKG}/{MAIN_ACTIVITY}")
            else:
                shell(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1")
            time.sleep(1.0)
        else:
            time.sleep(0.6)
    else:
        sys.exit(f"[dump] uiautomator dump 连续 {ATTEMPTS} 次失败（serial={SERIAL or '默认'}）：{last_err}")
    pr = adb("pull", dev, tmp, capture=True)
    if pr.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        sys.exit(f"[dump] 拉取 UI 树失败（serial={SERIAL or '默认'}）。设备在线吗？先 `adb devices` 确认。")
    if cache_screen:
        shutil.copyfile(tmp, _cache_path(cache_screen))
    return tmp


SYSTEMUI_PKG = "com.android.systemui"
# u2 出口默认只剥 SystemUI。target.json 可选字段 strip_packages（字符串数组）可**追加**要剥的窗口包名
# ——典型场景：Pixel 平板/大屏上导航栏 taskbar 属 launcher 包（com.google.android.apps.nexuslauncher），
# 其 id=back 与 App 自己的 back 形成 n=2 歧义。⚠️ 追加包名会改变全树匹配数 n/idx，等于改判已录脚本里
# `--index` 的语义——改这个字段后，该 App 的已录 flow 必须整体回归一遍才可信。默认不启用。
_STRIP_PKGS = frozenset({SYSTEMUI_PKG} | set(CFG.get("strip_packages") or []))


def _strip_systemui(xml, pkgs=_STRIP_PKGS):
    """从 u2 的 dump 里剥掉 SystemUI（状态栏/导航栏）等窗口，让 u2 后端与 shell 后端看到同一棵树。

    u2 的 `dump_hierarchy()` dump **所有窗口**，而 `adb shell uiautomator dump` 只 dump **当前活跃
    窗口**。实测同一屏 u2 134 个节点 / shell 108 个，多出来的 26 个几乎全是状态栏（clock / wifi_combo /
    battery / 一堆通知图标的 content-desc）。这些节点没人会去点，留着的坏处是实打实的：它们参与
    **全树匹配数**统计，`--index` 会跟着错行——那样"切后端只变快、语义不变"就不成立了。

    所以在后端出口就剥掉，下游（nodes / find / tapid / waitfor / sweep / .dumpcache 缓存）一律看到
    对齐后的树，不必每个命令各自传排除参数（尤其 `--from-cache` 那条路读的是缓存 XML，漏掉它就会
    出现"nodes 报的 index 和 tapid 实际数的 index 不一致"这种极难查的错行）。
    剥完实测：108 == 108，节点集合完全一致，59 个共有选择器匹配数无一不同（见 decisions #30）。
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return xml  # 解析不了就原样返回，让下游的解析错误处理去报
    removed = [c for c in list(root) if c.get("package") in pkgs]
    for c in removed:
        root.remove(c)
    return ET.tostring(root, encoding="unicode") if removed else xml


def _u2_dump_xml(retries=2):
    """u2 dump_hierarchy，带重连重试。atx server 会被系统省电策略/内存压力瞬时杀掉，在飞的那次
    dump 抛「Remote end closed connection」——这是 u2 后端的固有脆弱点（保活，见 gotchas.md/decisions #30）。
    撞上就丢弃死连接、重连一次再来（u2.connect 内建 healthcheck 会把 server 重新拉起），
    别让一次瞬断崩掉整条 flow。连续失败才放弃。"""
    global _U2_DEV
    last = "未知"
    for i in range(retries + 1):
        try:
            xml = _strip_systemui(_u2_device().dump_hierarchy())
            if xml and "<hierarchy" in xml:
                return xml
            last = "dump_hierarchy 返回空/无 <hierarchy>"
        except Exception as e:
            last = str(e)
            _U2_DEV = None  # 丢弃可能已死的连接；下次 _u2_device() 重连并触发 healthcheck 拉起 server
        if i < retries:
            print(f"[dump] u2 dump 第{i + 1}次失败（{last}），重连重试…", file=sys.stderr)
            time.sleep(1.0)
    sys.exit(f"[dump] u2 dump 连续 {retries + 1} 次失败：{last}。atx server 反复掉线——"
             "把设备加进省电白名单，或临时改用 --dump-backend shell / target.json 切回 shell。")


def _dump_xml_to(path):
    """按当前后端把 UI 树 dump 成 XML 文件落到 path——给 cmd_ui 用（它要把 XML 存进证据目录 + 打印全树，
    需要的是原始 XML 文件而非节点迭代器，所以不复用 _dump_tree）。两后端产物同构。
    ⚠️ 两后端产物「同构」只指字段和层级，**排版不同**：u2(dump_hierarchy) 是缩进多行、
    一节点一行；shell(uiautomator dump) 是整份挤在一行。任何消费这份 XML 的代码都必须走
    XML 解析（ET / `bounds` 子命令），不能按行 grep/sed —— 见 cmd_bounds 的 docstring 和
    docs/gotchas.md 2026-07-29 条目。"""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if DUMP_BACKEND == "u2":
        path.write_text(_u2_dump_xml(), encoding="utf-8")
    else:
        shutil.copyfile(_dump_xml_shell(), path)


def _dump_root(cache_screen=None):
    """同 _dump_tree，但返回 XML 根元素（保留父子结构）。
    _dump_tree 返回的是扁平节点迭代器，拿不到「谁是谁的子节点」——canvas 自绘、没有
    resource-id 的控件只能靠「父控件 id + 第几个子节点」定位，那条路必须用这个。"""
    if DUMP_BACKEND == "u2":
        xml = _u2_dump_xml()
        if cache_screen:
            _cache_path(cache_screen).write_text(xml, encoding="utf-8")
        try:
            return ET.fromstring(xml)
        except ET.ParseError:
            sys.exit("[dump] UI 树解析失败（dump 可能为空或界面在动画中）。稍后重试或先 `ui` 观察。")
    try:
        return ET.parse(_dump_xml_shell(cache_screen)).getroot()
    except ET.ParseError:
        sys.exit("[dump] UI 树解析失败（dump 可能为空或界面在动画中）。稍后重试或先 `ui` 观察。")


def _dump_tree_u2(cache_screen=None):
    xml = _u2_dump_xml()  # 带重连重试，瞬断不崩
    # 缓存槽仍写成磁盘 XML，跟 shell 后端产物同构，--from-cache 走 _nodes_from 读文件两边通用
    if cache_screen:
        _cache_path(cache_screen).write_text(xml, encoding="utf-8")
    try:
        return ET.fromstring(xml).iter("node")
    except ET.ParseError:
        sys.exit("[dump] UI 树解析失败（dump 可能为空或界面在动画中）。稍后重试或先 `ui` 观察。")


def _center(bounds):
    m = _BOUNDS.search(bounds or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def _match_corner_tr(nodes):
    """找「右上角关闭 X」的中心坐标——给 sweep 的 by=corner-tr 用。
    某些全屏插屏（AdMob 视频创意 Episode/Watch Now、倒计时 → 阶段）的关闭键是无 text/desc/id 的
    小 Image/Button（clickable 有真有假），选择器规则够不着，但**恒在屏幕极右上角**（见 gotchas.md）。
    策略：屏宽从所有节点最大 x2 估；取中心落在右上角(cx>0.85W、40≤cy≤160，避开顶部状态栏区)、
    面积最小的那个节点的中心（关闭 X 是小方块，最小面积最像它）。找不到返回 None（不乱点）。
    只在 AdActivity 这类 scope 下由规则触发，普通界面不会误伤。"""
    boxes = []
    for n in nodes:
        m = _BOUNDS.search(n.get("bounds") or "")
        if m:
            boxes.append(tuple(map(int, m.groups())))
    if not boxes:
        return None
    W = max(x2 for _, _, x2, _ in boxes)
    best = None  # (area, (cx,cy))
    for x1, y1, x2, y2 in boxes:
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        area = (x2 - x1) * (y2 - y1)
        if cx > W * 0.85 and 40 <= cy <= 160 and 0 < area < 40000:
            if best is None or area < best[0]:
                best = (area, (cx, cy))
    return best[1] if best else None


def _match_outside_panel(nodes, panel_ids):
    """找「弹窗外空白处」的一个安全落点——给 sweep 的 by=outside-panel 用。
    某些系统 AlertDialog（如好评弹窗）设置了 setCanceledOnTouchOutside(true)，点击弹窗
    内容区（decorView）之外的任意位置就会关闭，不需要在弹窗里找具体的关闭按钮/文案。
    策略：按 panel_ids（如 parentPanel/customPanel）找到弹窗内容区的合并包围盒，优先取
    面板下方的空白居中点（实测：面板正上方紧贴边界~60px 处点击不会关闭——大概率还在
    Dialog Window 的阴影/触摸容差范围内算"内部"；下方留足 ≥150px 间距实测能关闭，见
    docs/gotchas.md）；下方空间不够才退而取上方（同样要求 ≥150px 间距）。
    返回 (point_or_None, panel_present)：panel_present=False 时 nodes 里压根没找到
    panel_ids，调用方不该做任何兜底动作；panel_present=True 但 point=None，说明面板
    确实在屏、只是算不出安全空白点（常见于 dump 只拿到弹窗自己这个悬浮窗、够不到背后
    App 主窗口节点，H 只能按面板自身包围盒估算、必然偏小——2026-08-31 真机实测
    RING/VOICE 系列踩过：面板 bounds 到 [x,1642]，可用来估算 H 的节点全在这个悬浮窗
    内，H 顶多算到 1642，上下都不够 150px 安全间距，误判"占满全屏"其实屏幕更高）。
    调用方对 panel_present=True 的 None 可以安全地退化成按返回键——面板已确认存在，
    对一个可取消对话框按返回是良定义动作，不是盲按。"""
    boxes = []
    for n in nodes:
        rid = n.get("resource-id") or ""
        if any(rid == pid or rid.endswith("/" + pid) for pid in panel_ids):
            m = _BOUNDS.search(n.get("bounds") or "")
            if m:
                boxes.append(tuple(map(int, m.groups())))
    if not boxes:
        return None, False
    px1 = min(b[0] for b in boxes); py1 = min(b[1] for b in boxes)
    px2 = max(b[2] for b in boxes); py2 = max(b[3] for b in boxes)
    W = max(px2, max((int(m.group(3)) for n in nodes if (m := _BOUNDS.search(n.get("bounds") or ""))), default=px2))
    H = max(py2, max((int(m.group(4)) for n in nodes if (m := _BOUNDS.search(n.get("bounds") or ""))), default=py2))
    cx = (px1 + px2) // 2
    GAP = 150  # 离面板边界的最小间距；实测 60px 太近点不掉，见上方 docstring
    if H - py2 >= GAP + 40:  # 优先面板下方（实测能可靠关闭）
        return (cx, min(H - 40, py2 + GAP)), True
    if py1 >= GAP + 120:  # 下方不够才退而取上方（避开状态栏 ~80px）
        return (cx, max(120, py1 - GAP)), True
    return None, True  # 面板确认在屏，但算不出安全空白点（常见于 H 被低估），交给调用方兜底


def _match_nodes(nodes, attr, value, partial, nocase=False):
    hits = []
    for n in nodes:
        v = n.get(attr, "")
        v_cmp, value_cmp = (v.lower(), value.lower()) if nocase else (v, value)
        ok = (value_cmp in v_cmp) if partial else (v_cmp == value_cmp or v_cmp.endswith("/" + value_cmp))
        if v and ok:
            c = _center(n.get("bounds"))
            if c:
                hits.append((c, v, n.get("bounds")))
    return hits


def _present_any(nodes, value, partial=True):
    """value 在 text 或 content-desc 任一命中即算「在屏」。非致命，只返回 True/False。
    nodes 必须是已 list() 的节点列表（_dump_tree 返回的是一次性迭代器，直接传会被首次匹配耗尽）。"""
    return bool(_match_nodes(nodes, "text", value, partial)
                or _match_nodes(nodes, "content-desc", value, partial))


def _find(by, value, index=0, partial=False, from_xml=None, from_cache=None, cache=None,
          timeout=0.0, interval=0.5, sweep_on_wait=True, nocase=False):
    """by ∈ {id,text,desc}。返回 (全部匹配, 第 index 个) 的中心坐标。
    - nocase：大小写不敏感匹配。Android 按钮常见 textAllCaps 渲染（控件实际 text 属性是全大写，
      如 "ALLOW"），而多语言查表存的译文是正常大小写（如 "Allow"），精确匹配会对不上——2026-08-04
      RING-SET-01 真机验证过：taptext 因这个大小写差异点空，`||true` 兜底吞掉失败，弹窗一直挡在屏幕上，
      后续控件永远等不到，最终超时误判 needs_human。这类"按钮大写、译文表正常大小写"的坑具有普遍性，
      不止这一个弹窗，所以做成通用选项而非只在这一处硬编码大写字符串。
    - from_xml：从已有 dump 定位（省去重新 dump，同屏多次点击复用）。
    - from_cache：screen_id，命中 .dumpcache 则等价 from_xml（免 dump）；未命中则照常活 dump，
      并把这次结果顺手写进该缓存槽（下次/下一条命令再用就能命中）。
    - cache：screen_id，活 dump 时顺手把这次结果写进该缓存槽（不影响本次是否复用旧缓存）。
    - timeout>0：找不到时轮询等待（每 interval 秒重新 dump），治"界面还没加载完"这类瞬时失败。
      from_xml/命中的 from_cache 是静态文件，不轮询。
    - sweep_on_wait：等待轮询期间每轮先插一次轻量 sweep（见 _sweep_loop）——2026-07-22 真机
      撞过 CMP 隐私同意弹窗渲染时机不固定，早前固定短窗 sweep 一过就不再清障，弹窗晚到时
      死等到超时才判失败（DL-TT-01，见 docs/gotchas.md）。等不到目标多半就是被这类广告/权限/
      同意弹窗挡住，先试着点掉比死等更快；sweep 本身幂等、没有可点的东西时是安全 no-op，
      不会误伤本来就该慢慢加载的正常界面。传 False 关闭（比如故意要断言"弹窗一直在"的场景）。
      2026-08-18 起：这轮 sweep 真的点掉了什么（规则库确认命中，不是空转），就把倒计时续
      SWEEP_WAIT_GRACE_S 秒（封顶 SWEEP_WAIT_MAX_EXTENDS 次）——清障本身要花时间，原来这几秒
      白白算在调用方传的固定 timeout 里，等于变相缩短了清障之后留给目标控件真正渲染出来的
      时间，VOICE-CORE-01 真机踩过（见 docs/decisions.md #57）。没点掉任何东西（真的只是在
      正常加载）不续期，不会让"路径真的错了"这类情况被掩盖成长时间空等。"""
    attr = {"id": "resource-id", "text": "text", "desc": "content-desc"}[by]
    if from_cache and not from_xml:
        cp = _cache_path(from_cache)
        if cp.exists():
            from_xml = str(cp)
        else:
            cache = cache or from_cache
    start = time.monotonic()
    deadline = start + timeout
    extends = 0
    while True:
        nodes = _nodes_from(from_xml) if from_xml else _dump_tree(cache_screen=cache)
        hits = _match_nodes(nodes, attr, value, partial, nocase=nocase)
        if hits:
            break
        if from_xml or timeout <= 0:
            sys.exit(f"[find] 没找到 {by}={value!r}（partial={partial}）。界面可能已变，先跑 `ui` 重新观察。")
        if time.monotonic() >= deadline:
            extra = f"（含清障续期{extends}次，共多等{extends * SWEEP_WAIT_GRACE_S:.0f}s）" if extends else ""
            sys.exit(f"[find] 等待 {timeout}s{extra} 仍未出现 {by}={value!r}（超时，已尝试清障仍未出现）。"
                     "界面可能已变，需重新观察或记失败。")
        if sweep_on_wait:
            if _sweep_loop(2, 0.4, 1, verbose=False) and extends < SWEEP_WAIT_MAX_EXTENDS:
                deadline += SWEEP_WAIT_GRACE_S
                extends += 1
        time.sleep(interval)
    if index >= len(hits):
        sys.exit(f"[find] {by}={value!r} 只有 {len(hits)} 个匹配，index={index} 越界。")
    return hits, hits[index]


def cmd_find(args):
    """只定位、不点击：打印匹配到的元素中心坐标，供调试。"""
    hits, _ = _find(args.by, args.value, partial=args.partial, from_xml=args.from_xml,
                     from_cache=args.from_cache)
    for i, (c, v, b) in enumerate(hits):
        print(f"  [{i}] {args.by}={v}  center={c}  bounds={b}")


def _bounds_tuple(el):
    m = _BOUNDS.search(el.get("bounds") or "")
    return tuple(map(int, m.groups())) if m else None


def cmd_bounds(args):
    """打印控件（或它第 N 个子节点）的 bounds/center，机器可读，供固化脚本现算坐标。

    为什么要有这条命令：canvas 自绘的控件没有 resource-id（MP3Cutter 音频分割页的波形就是
    这样——三段波形+分割线全画在 audio_container 下唯一一个匿名 android.view.View 里），
    find/tapid 那条链路只吃扁平节点列表，够不着「按父 id + 第几个子节点」这种定位方式。

    【别再在 bash 里 grep/sed 抠 XML】固化脚本以前是自己 `ui` 拿整份 XML 再
    `grep -A1 '<父控件id>' | tail -1 | sed 's/.*bounds="\\[..\\]".*/../'`，这只在
    「一节点一行」的排版下成立，而两个 dump 后端排版不一样（见 _dump_xml_to）：
      - u2：缩进多行 → grep -A1 拿到的正是下一行那个子节点，侥幸算对；
      - shell：整份 XML 就一行 → grep -A1 拿到整个文件，sed 的贪婪 `.*` 抠到的是
        **最后一个** bounds（状态栏 [0,0][W,56]），坐标算出来点在状态栏上。
    2026-07-29 SPLIT-CORE-02 在 shell 后端真机上就这么翻车：点选中间段的 tap 落到状态栏、
    没点中任何段，选中态还是第2次分割后默认选中的最后一段，于是删掉了第3段（详见
    docs/gotchas.md）。本命令统一走 ET 解析，与后端/排版无关。

    输出（每行一个 KEY=值，值内以空格分隔，bash 可直接 read）：
      BOUNDS=l t r b / CENTER=cx cy / SIZE=w h，带 --child 时额外 PARENT_BOUNDS=l t r b
    """
    start = time.monotonic()
    attr = {"id": "resource-id", "text": "text", "desc": "content-desc"}[args.by]
    src = args.from_xml
    if args.from_cache and not src:
        cp = _cache_path(args.from_cache)
        if cp.exists():
            src = str(cp)
    while True:
        if src:
            try:
                root = ET.parse(src).getroot()
            except (ET.ParseError, OSError) as e:
                sys.exit(f"[bounds] 读取 {src} 失败：{e}")
        else:
            root = _dump_root(cache_screen=args.from_cache)
        hits = []
        for n in root.iter("node"):
            v = n.get(attr, "")
            ok = (args.value in v) if args.partial else (v == args.value or v.endswith("/" + args.value))
            if v and ok:
                hits.append(n)
        if hits:
            break
        if src or args.timeout <= 0 or time.monotonic() - start >= args.timeout:
            sys.exit(f"[bounds] 没找到 {args.by}={args.value!r}（partial={args.partial}）。"
                     "界面可能已变，先跑 `ui` 重新观察。")
        time.sleep(args.interval)
    if args.index >= len(hits):
        sys.exit(f"[bounds] {args.by}={args.value!r} 只有 {len(hits)} 个匹配，index={args.index} 越界。")
    el = hits[args.index]
    parent_b = None
    if args.child is not None:
        # --child 接受「0」也接受「2,0,1」这样的多级路径（逐级下钻），后者用于定位嵌在几层
        # 匿名容器里、自身 id/text/desc 全空的控件（如 MP3Cutter 剪辑器页左上角返回箭头，
        # 三个属性全空，只能按 toolbar → 第0个子节点 这样锚，见 recorder.py 的 anc 字段）。
        parent_b = _bounds_tuple(el)
        try:
            hops = [int(x) for x in str(args.child).split(",") if x.strip() != ""]
        except ValueError:
            sys.exit(f"[bounds] --child {args.child!r} 不是合法的子节点路径（要么单个数字 0，要么逗号分隔 2,0,1）。")
        if not hops:
            sys.exit("[bounds] --child 路径为空。")
        for depth, ci in enumerate(hops):
            kids = [k for k in el if k.tag == "node"]
            if ci >= len(kids):
                sys.exit(f"[bounds] {args.by}={args.value!r} 沿 --child {args.child} 走到第 {depth + 1} 层时越界："
                         f"该层只有 {len(kids)} 个子节点，要第 {ci} 个（界面结构变了？先跑 `ui` 看树）。")
            el = kids[ci]
    b = _bounds_tuple(el)
    if not b:
        sys.exit(f"[bounds] 命中的节点没有可解析的 bounds 属性：{el.get('bounds')!r}")
    l, t, r, bo = b
    print(f"BOUNDS={l} {t} {r} {bo}")
    print(f"CENTER={(l + r) // 2} {(t + bo) // 2}")
    print(f"SIZE={r - l} {bo - t}")
    if parent_b:
        print("PARENT_BOUNDS={} {} {} {}".format(*parent_b))


def cmd_nodes(args):
    """把当前屏 UI 树输出成 JSON 节点表（stdout 纯 JSON），供录制器/桌面壳消费。

    为什么不让消费方自己解析 `ui` 吐的 XML：录制器要的不只是 bounds，更关键的是**每个候选
    选择器在全树的匹配数**——`taptext 重命名` 会同时命中对话框标题和确认按钮（见
    flow_cut_save.sh 头注那个真踩过的坑），这种歧义只有在"人选中这个控件的当下"就告警才
    拦得住，留到回放时才发现，已经点错了。匹配语义与 `_match_nodes` 的精确模式严格对齐
    （id 走 `endswith("/"+短名)` 或全等、text/desc 走全等，且节点必须有可解析 bounds），
    所以这里报 n=1 的选择器，`tapid/taptext/tapdesc` 拿去点必然唯一命中；n>1 时给出的
    idx 就是该节点在这个选择器下的 `--index` 值（同为文档序，与 _match_nodes 一致）。

    自身三个属性全空、选择器够不着的控件（真实例子：MP3Cutter 剪辑器页左上角返回箭头是个
    id/text/desc 全空的 ImageButton；同屏 go_faq 里的图标 ImageView 也是）不会被丢掉，而是带上
    `anc` —— 最近的那个**有唯一选择器的祖先** + 从它数下来的子节点索引路径，正好喂给
    `bounds <by> <v> --child <路径>`，所以这类控件的坐标同样是脚本运行时现算的，不是写死像素。

    输出：{"w","h","count","nodes":[{i,b:[l,t,r,b],c:[cx,cy],cls,clk,id,text,desc,
                                    sels:[{by,v,n,idx}], anc:{by,v,child:"2,0"}|null}]}
    sels 已排序：唯一匹配的排前，同等唯一性下 id > text > desc（与固化脚本的选择器偏好一致）。
    """
    print(json.dumps(build_nodes(_dump_root(cache_screen=args.cache_screen),
                                 set(args.skip_pkg or [])), ensure_ascii=False))


def build_nodes(root, skip_pkgs=()):
    """cmd_nodes 的核心：XML 根 Element → 节点表 dict（不打印、不 dump、不碰设备）。
    抽出来是给常驻录制服务（recorder_daemon）内存里直接调用的——它自己持有热 dump 的树，
    不该为了拿节点表再起一个 adbkit 子进程。CLI 的 cmd_nodes 只是它的打印壳。"""
    # 展平但**保留层级路径**：path 是从根数下来的子节点索引序列，与 cmd_bounds 的 --child 同一套
    # 语义（都只数 tag=="node" 的子节点），所以这里给出的 anc.child 能被 --child 原样吃下。
    flat = []

    def walk(e, path):
        for i, k in enumerate([k for k in e if k.tag == "node"]):
            flat.append((k, path + [i]))
            walk(k, path + [i])

    walk(root, [])
    raw = []
    for e, path in flat:
        b = _bounds_tuple(e)
        rid = e.get("resource-id") or ""
        raw.append({
            "path": path, "b": list(b) if b else None,
            "pkg": e.get("package") or "",
            "cls": (e.get("class") or "").split(".")[-1],
            "clk": e.get("clickable") == "true",
            "id": _clean(rid.split("/")[-1]),
            "text": _clean(e.get("text") or ""),
            "desc": _clean(e.get("content-desc") or ""),
        })
    # skip_pkg：整包排除（如 com.android.systemui 状态栏）。**必须在统计匹配数之前排除**，
    # 否则 n/idx 里仍含被排除节点，`--index` 会错行。为什么需要这个：u2 后端 dump 的是**所有
    # 窗口**（shell 只 dump 当前活跃窗口），同一屏实测 u2 134 个节点 / shell 108 个，多出来的
    # 几乎全是状态栏（clock/wifi/battery/通知图标）——录制器根本不需要，留着还会污染匹配数。
    # 排除后两后端对 App 控件的视图基本对齐，换后端不改变 --index 语义（见 decisions #30）。
    skip = set(skip_pkgs)
    keep_node = lambda n: bool(n["b"]) and n["pkg"] not in skip
    # 匹配数只统计有 bounds 的节点：_match_nodes 要求 center 可解析，无 bounds 的节点
    # tapid/taptext 本来就够不着，算进去会让 n/idx 与真实点击行为对不上。
    total = {"id": {}, "text": {}, "desc": {}}
    for n in raw:
        if not keep_node(n):
            continue
        for by in total:
            if n[by]:
                total[by][n[by]] = total[by].get(n[by], 0) + 1
    seen = {"id": {}, "text": {}, "desc": {}}
    for n in raw:
        sels = []
        if keep_node(n):
            for by in ("id", "text", "desc"):
                v = n[by]
                if not v:
                    continue
                idx = seen[by].get(v, 0)
                seen[by][v] = idx + 1
                sels.append({"by": by, "v": v, "n": total[by][v], "idx": idx})
            sels.sort(key=lambda s: (s["n"] > 1, ("id", "text", "desc").index(s["by"])))
        n["sels"] = sels
    by_path = {tuple(n["path"]): n for n in raw}
    out = []
    for i, n in enumerate(raw):
        if not keep_node(n):
            continue  # 无 bounds（画不出框也点不了）或属于被排除的包，不给录制器当靶子
        anc = None
        if not n["sels"]:
            p = n["path"]
            for k in range(len(p) - 1, 0, -1):  # 从最近的父节点往上找第一个能唯一定位的祖先
                a = by_path.get(tuple(p[:k]))
                uniq = next((s for s in (a or {}).get("sels", []) if s["n"] == 1), None)
                if uniq:
                    anc = {"by": uniq["by"], "v": uniq["v"], "child": ",".join(map(str, p[k:]))}
                    break
        l, t, r, bo = n["b"]
        out.append({**{k: v for k, v in n.items() if k != "path"},
                    "i": i, "c": [(l + r) // 2, (t + bo) // 2], "anc": anc})
    return {
        "w": max((n["b"][2] for n in raw if keep_node(n)), default=0),
        "h": max((n["b"][3] for n in raw if keep_node(n)), default=0),
        "count": len(out), "nodes": out,
    }


def _tap_selector(by, args, hold_ms=None):
    """hold_ms 为空=普通点击；给了值=长按不移动（起止点写成同一坐标的 swipe，见 cmd_longpress）。"""
    hits, (center, v, b) = _find(by, args.value, index=args.index, partial=args.partial,
                                 from_xml=args.from_xml, from_cache=args.from_cache,
                                 timeout=args.timeout, interval=args.interval,
                                 nocase=getattr(args, "nocase", False))
    if len(hits) > 1:
        print(f"[warn] {by}={args.value!r} 有 {len(hits)} 个匹配，点第 {args.index} 个 ({v})", file=sys.stderr)
    if hold_ms:
        shell(f"input swipe {center[0]} {center[1]} {center[0]} {center[1]} {hold_ms}")
        print(f"[longpress] {by}={v} @ {center} 按住 {hold_ms}ms（bounds={b}）")
    else:
        shell(f"input tap {center[0]} {center[1]}")
        print(f"[tap] {by}={v} @ {center}（bounds={b}）")


def cmd_waitfor(args):
    """轮询等待某元素出现（治瞬时/加载慢）。找到=exit0，超时=exit非0，供大脑判断是否重试或记失败。
    --cache 给定时，命中那一刻的 dump 顺手存进 .dumpcache，供紧接着的 tapid/taptext --from-cache 复用。"""
    _, (center, v, b) = _find(args.by, args.value, partial=args.partial, cache=args.cache_screen,
                              timeout=max(args.timeout, 0.5), interval=args.interval)
    print(f"[waitfor] 出现 {args.by}={v} @ {center}")


def cmd_dismiss(args):
    """若某弹窗标志元素(如评分框 lib_rate_button)在屏，点弹窗外(默认顶部)关闭它。
    用于开跑前清掉间歇弹出的评分/提示框，避免打断流程。"""
    attr = {"id": "resource-id", "text": "text", "desc": "content-desc"}[args.by]
    hits = _match_nodes(_dump_tree(), attr, args.value, True)
    if hits:
        shell(f"input tap {args.x} {args.y}")
        print(f"[dismiss] 检测到 {args.by}={args.value}，已点外部({args.x},{args.y})关闭")
    else:
        print(f"[dismiss] 无 {args.by}={args.value}，跳过")


# ---------- 通用广告/弹窗清障（规则库驱动） ----------

AD_RULES_PATH = ROOT / "config/ad_rules.json"
_ANY_SCOPE = {"任意页面", "*", "any", ""}
_ATTR = {"id": "resource-id", "text": "text", "desc": "content-desc"}


def _current_focus():
    """当前前台窗口组件串，供 sweep 判定规则作用页(scope)。取 dumpsys window 的 mCurrentFocus 整行，
    退化再看 mFocusedApp / activity 的 ResumedActivity。返回原始行文本，scope 用子串命中即可——
    不同 Android 版本 mCurrentFocus 里组件写法有的是 pkg/Activity、有的是全类名，子串匹配都稳。"""
    out = shell("dumpsys window").stdout or ""
    m = re.search(r"mCurrentFocus=Window\{[^}]*\}", out)
    if m:
        return m.group(0)
    m = re.search(r"mFocusedApp=\S.*", out)
    if m:
        return m.group(0).strip()
    out2 = shell("dumpsys activity activities").stdout or ""
    m = re.search(r"(?:topResumedActivity|ResumedActivity|mResumedActivity)=\S.*", out2)
    return m.group(0).strip() if m else ""


def load_ad_rules(path=None):
    p = pathlib.Path(path) if path else AD_RULES_PATH
    if not p.exists():
        sys.exit(f"[sweep] 找不到规则库 {p}（默认 config/ad_rules.json）。")
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("rules", [])
    except json.JSONDecodeError as e:
        sys.exit(f"[sweep] 规则库 JSON 解析失败：{e}")


def cmd_focus(args):
    """打印当前前台窗口组件串——写 sweep 新规则时用来确认某广告页的 scope 该填什么子串。"""
    print(_current_focus())


_TERMINAL_BY = ("corner-tr", "keyevent-back", "force-stop")


def _sweep_one_round(nodes, focus, rules, only=None, dry_run=False, escalate=None):
    """规则库里挑一条命中的就点掉，返回 (rule_id, by, value, cx, cy) 或 None（没命中不动手）。
    单轮逐规则、逐 match 选择器按序试，第一个命中即点即返回——被 cmd_sweep 和内部等待重试
    （_wait_with_sweep）共用，逻辑只写一处。

    escalate：_sweep_loop 传入的"已证明点了没用"的 rule id 集合——命中该规则时跳过前面
    的 text/id/desc 类选择器，只保留 _TERMINAL_BY（corner-tr/keyevent-back/force-stop）
    这几个结构化/系统级兜底。见 _sweep_loop 里 escalate 的计算逻辑注释。"""
    for rule in rules:
        if only and rule.get("id") not in only:
            continue
        if not rule.get("enabled", True):
            continue
        scope = rule.get("scope", "")
        if not (scope in _ANY_SCOPE or (scope and scope in focus)):
            continue
        matches = rule.get("match", [])
        if escalate and rule.get("id") in escalate:
            matches = [m for m in matches if m.get("by") in _TERMINAL_BY]
        for sel in matches:
            by = sel.get("by", "id")
            if by == "corner-tr":
                # 右上角关闭 X（无 text/desc/id 的 Image/Button）——结构化定位，不靠盲点坐标。
                # 放规则 match 列表最后，前面的 text/desc/id 选择器优先；都没命中才兜这一发。
                c = _match_corner_tr(nodes)
                if c:
                    cx, cy = c
                    if not dry_run:
                        shell(f"input tap {cx} {cy}")
                    return (rule.get("id"), by, f"@({cx},{cy})", cx, cy)
                continue
            if by == "keyevent-back":
                # 终极兜底：整页在 dump 里一个可用节点都摸不到（纯 WebView 渲染的插屏创意，
                # 连 corner-tr 需要的候选 box 都凑不出）——按系统 BACK 键退出该 Activity。
                # 无条件命中（不看树），必须放在 match 列表最后一位，且只应出现在插屏类
                # scope（如 AdActivity）下，避免误伤正常界面。真机验证见 gotchas.md
                # 2026-07-28「插屏广告 WebView 摸不到节点」条目。
                if not dry_run:
                    shell("input keyevent 4")
                return (rule.get("id"), by, "KEYCODE_BACK", -1, -1)
            if by == "force-stop":
                # 比 keyevent-back 更狠的终极兜底：广告点击穿透跳进了一个有自己完整返回栈的
                # 真实 App（如 com.android.vending 商店首页/分类页），BACK 只会在它内部一层层
                # 往回翻页，翻几次都退不出来（2026-09-04 三星A05s真机复现：连按 3 次 BACK 全部
                # 命中同一个 mCurrentFocus 窗口，页面在 vending 内部切来切去，就是不退出）。
                # 用 `am force-stop` 直接杀掉整个进程，不管返回栈多深，一步到位；退出后交回
                # flow 脚本自己的「App 不在前台，重新拉起」重试逻辑去拉回被测 App。sel["package"]
                # 缺省时退化用 scope 本身（要求 scope 就是精确包名，不能是子串/通配）。
                pkg = sel.get("package") or scope
                if not dry_run:
                    shell(f"am force-stop {pkg}")
                return (rule.get("id"), by, f"am force-stop {pkg}", -1, -1)
            if by == "outside-panel":
                # 点弹窗外空白处关闭（setCanceledOnTouchOutside 类弹窗，如好评弹窗）。
                # sel["of"] 给弹窗内容区的 id 列表（如 parentPanel/customPanel），
                # 面板不在树里（弹窗还没渲染/已关）就不命中，不乱点。
                pt, present = _match_outside_panel(nodes, sel.get("of", []))
                if pt:
                    cx, cy = pt
                    if not dry_run:
                        shell(f"input tap {cx} {cy}")
                    return (rule.get("id"), by, f"@({cx},{cy})", cx, cy)
                if present:
                    # 面板确认在屏，只是算不出安全空白点（常见于 dump 只拿到弹窗自己这个
                    # 悬浮窗、够不到背后 App 主窗口节点，导致可用高度被低估、误判"占满全屏"，
                    # 2026-08-31 真机实测见 _match_outside_panel 文档）。面板已确认存在，
                    # 对可取消对话框按返回是良定义动作，退化成返回键，不算盲按。
                    if not dry_run:
                        shell("input keyevent 4")
                    return (rule.get("id"), by, "KEYCODE_BACK(outside-panel兜底)", -1, -1)
                continue
            hits = _match_nodes(nodes, _ATTR[by], sel["value"], sel.get("partial", False))
            if hits:
                (cx, cy), v, _b = hits[0]
                if not dry_run:
                    shell(f"input tap {cx} {cy}")
                return (rule.get("id"), by, v, cx, cy)
    return None


def _sweep_loop(rounds, interval, patience, rules=None, only=None, dry_run=False, verbose=True):
    """通用弹窗清障轮询主体：每轮 dump 一次界面，规则库里找一条命中就点掉（点完界面会变，
    下一轮重新 dump）；连续 patience 轮无命中即认为界面已清干净，提前收工。返回命中列表。
    rules=None 时读默认规则库；被 cmd_sweep（CLI）和 _wait_with_sweep（内部等待重试）共用。

    「命中却点了没用」自动升级到更强兜底（2026-09-04 三星Note9真机复现 SPLIT-CORE-01 时
    发现）：某些广告 creative 的 desc="Close"/text="Skip" 这类节点确实存在于 accessibility
    树里、坐标也点了，但视觉上被广告自己的另一层遮罩挡住，触摸事件传不到真正的关闭回调——
    dump 出来一切正常、tap 也执行了，界面却纹丝不动，真机连续 15+ 轮全部重复命中同一个
    desc=Close @ (62,62)，`mCurrentFocus` 的窗口 hash 全程没变过一次。这类选择器排在
    match 列表前面，只要它还命中，_sweep_one_round 每轮都会在它这里 return，后面排着的
    corner-tr/keyevent-back 兜底永远轮不到——即使这两个兜底本来能一发解决（真机验证：手动
    补一次系统 BACK 键立刻退出）。修法：记录上一轮命中的 (rule_id, by)，如果这一轮的
    `_current_focus()` 跟上一轮点击前完全相同（=上一次点击没有改变前台窗口）且上一次用的
    不是终极兜底选择器，就把该 rule 加进 escalate 集合，之后这条规则只保留 corner-tr/
    keyevent-back/force-stop 这几个不依赖"点中了会不会真的生效"的结构化/系统级手段。"""
    rules = rules if rules is not None else load_ad_rules()
    only_set = set(only) if only else None
    fired, quiet = [], 0
    prev_focus, prev_hit, escalate = None, None, set()
    for rnd in range(1, rounds + 1):
        focus = _current_focus()
        # 开屏 IAP 有持续动画，shell dump 可能报 could not get idle state。
        # 仅显式声明 focus_only、精确限定组件且唯一动作是 BACK 的规则可绕过 dump。
        # 其他规则仍需正常读取节点，不能提前触发广告的无条件 BACK 兜底。
        focus_rules = [r for r in rules if r.get("focus_only")
                       and r.get("scope", "").count("/") == 1
                       and r.get("scope") not in _ANY_SCOPE
                       and len(r.get("match", [])) == 1
                       and r["match"][0].get("by") == "keyevent-back"]
        focus_hit = _sweep_one_round([], focus, focus_rules, only_set, dry_run)
        if focus_hit:
            if verbose:
                tag = "[命中]" if dry_run else "[点掉]"
                print(f"{tag} 第{rnd}轮 {focus_hit[0]}: keyevent-back=KEYCODE_BACK @ (-1,-1)")
            fired.append(focus_hit)
            quiet = 0
            prev_focus, prev_hit = focus, focus_hit
            if rnd < rounds:
                time.sleep(interval)
            continue
        if prev_hit and focus == prev_focus and prev_hit[1] not in _TERMINAL_BY:
            escalate.add(prev_hit[0])
        try:
            nodes = list(_dump_tree())
        except SystemExit:
            time.sleep(interval)  # dump 失败多为界面在动画/瞬时，歇一下再来
            prev_focus, prev_hit = focus, None
            continue
        hit = _sweep_one_round(nodes, focus, rules, only_set, dry_run, escalate=escalate)
        if hit:
            if verbose:
                rid, by, v, cx, cy = hit
                tag = "[命中]" if dry_run else ("[点掉/升级兜底]" if rid in escalate else "[点掉]")
                print(f"{tag} 第{rnd}轮 {rid}: {by}={v} @ ({cx},{cy})")
            fired.append(hit)
            quiet = 0
        else:
            quiet += 1
            if quiet >= patience:
                break
        prev_focus, prev_hit = focus, hit
        if rnd < rounds:
            time.sleep(interval)
    return fired


def cmd_sweep(args):
    """通用广告/弹窗清障器：按规则库(config/ad_rules.json)扫当前界面，命中就点掉。
    幂等、尽力而为——没广告是正常状态，不当失败(始终 exit0)。每轮只点一个(点完界面会变，
    下一轮重新 dump)；连续 --patience 轮无命中即认为界面已清干净，提前收工。
    广告关闭类规则靠 scope 卡在对应 SDK 全屏页才动手，不会误伤 App 正常界面；
    权限/系统弹窗类作用页为任意页面。调用时机由执行大脑掌握（如进广告位后、每步之间兜底）；
    另外 _find/cmd_shot 的等待重试内部也会自动插一轮（见 _wait_with_sweep），等不到目标时
    先尝试清障，不必每条 flow 脚本各自在关键步骤前手动插 sweep。"""
    rules = load_ad_rules(args.rules)
    only = set(x for x in args.only.split(",") if x) if args.only else None
    fired = _sweep_loop(args.rounds, args.interval, args.patience, rules=rules, only=only,
                         dry_run=args.dry_run)
    print(f"[sweep] 处理 {len(fired)} 个广告/弹窗。" if fired else "[sweep] 界面干净，无可清理项。")


def cmd_tapid(args):
    _tap_selector("id", args)


def cmd_taptext(args):
    _tap_selector("text", args)


def cmd_tapdesc(args):
    _tap_selector("desc", args)


def cmd_longpressid(args):
    _tap_selector("id", args, hold_ms=args.hold_ms)


def cmd_longpresstext(args):
    _tap_selector("text", args, hold_ms=args.hold_ms)


def cmd_longpressdesc(args):
    _tap_selector("desc", args, hold_ms=args.hold_ms)


def cmd_text(args):
    """`input text` 打字受设备当前输入法状态摆布：联想式 IME（拼音等）会把原始按键拦截改写成乱码
    （见 docs/gotchas.md 2026-07-21）。这个状态没法在打字前用 adb 可靠探测——2026-07-27 真机实测过：
    Gboard 不接入标准 subtype 框架（`settings get secure selected_input_method_subtype` 恒为 -1），
    `dumpsys input_method` 也没有能读到"当前语言"的字段；唯一能看出当前是拼音还是英文的地方是
    软键盘空格键上的文案（拼音/English），而 `uiautomator dump` 只抓 App 自己的窗口，键盘是独立
    系统悬浮窗，压根不在树里、截图肉眼看之外没有别的路子。所以只能退而求其次，在打完之后校验
    结果：原文本是否原样出现在当前 UI 树的某个控件上。默认不开（怕跟已固化脚本里各自的
    读回重试逻辑打架，见 flow_cut_edge02.sh/flow_split_core01.sh 等），新写的、且没有自带读回校验
    的输入步骤建议加 --assert-typed。"""
    # 空格需转义成 %s
    t = args.value.replace(" ", "%s")
    print(shell(f"input text {shlex.quote(t)}").stdout)
    if args.assert_typed:
        nodes = list(_dump_tree())
        if not _present_any(nodes, args.value, partial=False):
            sys.exit(f"[text] 打完之后界面上找不到原文 {args.value!r}，疑似被输入法联想/转写打乱"
                      f"（常见于设备当前输入法语言不是英文，如 Gboard 切到拼音）。请弹出软键盘看"
                      f"空格键文案确认，切回不带联想的纯英文键盘后重试。")


def cmd_key(args):
    print(shell(f"input keyevent {args.code}").stdout)


def cmd_swipe(args):
    print(shell(f"input swipe {args.x1} {args.y1} {args.x2} {args.y2} {args.ms}").stdout)


def cmd_longpress(args):
    """长按不移动：原地按住 hold_ms 后松手（弹出上下文菜单/长按删除确认这类只需要按住、不用
    拖动的场景）。复用 `input swipe`（起止点写成同一坐标）而不是照搬 longdrag 的
    motionevent/u2 双通道——那套是为了在按住途中真的移动，这里压根不移动，`input swipe`
    从很老的 Android 版本起就有，不需要 longdrag 为兼容老设备找的那条退路。"""
    print(shell(f"input swipe {args.x} {args.y} {args.x} {args.y} {args.hold_ms}").stdout)


def _u2_device_soft():
    """尽力拿一个 uiautomator2 Device，拿不到返回 None（不 sys.exit）——跟 dump 专用的
    `_u2_device()` 区别在于这个只给 longdrag 的 shell-motionevent 失败兜底用，拿不到
    就该让调用方自己决定怎么报错，不能替它退出。"""
    global _U2_DEV
    if _U2_DEV is not None:
        return _U2_DEV
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import uiautomator2 as u2
        _U2_DEV = u2.connect(SERIAL) if SERIAL else u2.connect()
        return _U2_DEV
    except Exception:
        return None


def cmd_longdrag(args):
    """长按后拖动（真正的"长按+拖拽"手势，用于列表项/时间轴音轨这类需要先触发长按
    才能进入拖拽态的控件）。`input swipe`/`input draganddrop` 是一次性插值的触摸事件流，
    起手到开始移动之间几乎没有停顿，够不着 App 内部"按住不放 ≥ 长按阈值(~500ms)才认为
    进入拖拽态"的判断，实测两者都拖不动（见 docs/gotchas.md）。
    本命令按真实手势拆成三段离散事件：DOWN 按住原地不动 hold_ms（默认 1200ms）→ 分 steps
    段线性插值 MOVE 到终点（默认 600ms/8 段，但每段实际间隔有 300ms 下限，见下）→ UP 松手。
    【hold_ms 取值坑，2026-07-21 实测踩过】系统长按阈值理论上 ~500ms，但 700ms 这个
    "刚过线"的值在真机上时灵时不灵（同一段代码、同样坐标，第一次能拖动，MIX-CORE-01
    固化脚本里再跑几次就完全拖不动了，日志里两次显示的坐标和时序参数肉眼看不出区别）；
    换成 1200ms 后反复重跑都稳定拖得动。**别把 hold_ms 调回 700ms 附近这类"看起来够用"
    的边界值**，宁可多等一点也要稳。
    【两条通道 + 每段间隔下限，2026-07-28 真机实测踩过】默认优先走 `adb shell input
    motionevent`：DOWN 这一发同时兼当"探测"——Android 9 及更早的一些机型（实测 OPPO
    CPH2015）的 `input` CLI 根本没有 motionevent 子命令（报 "Unknown command:
    motionevent"），这条通道会整个空跑，且 shell() 不查返回码，脚本会误判"已拖动"。
    探测到不支持时回退到 uiautomator2 的 `touch.down/move/up`（走设备上的 UiAutomator
    注入通道，不依赖 input CLI，兼容性覆盖面更广）。但换到 u2 通道后又踩了第二个坑：
    长按能被识别（按住时截图能看到轨道块出现选中边框），可原来 75ms/步（duration_ms=600
    /steps=8 的默认值）这个节奏太快，移动完全不生效；把每步间隔提到 300ms 才成功拖动
    （总时长从没变化变成确实变长）。所以两条通道都统一给每步间隔设了 300ms 下限——
    这个下限别为了"跑快点"调低，多数用例这点耗时增量可忽略，但决定了老/低端 Android
    设备上拖不拖得动。"""
    x1, y1, x2, y2 = args.x1, args.y1, args.x2, args.y2
    hold_s = args.hold_ms / 1000.0
    step_s = max((args.duration_ms / max(1, args.steps)) / 1000.0, 0.3)

    probe = shell(f"input motionevent DOWN {x1} {y1}")
    if probe.returncode == 0 and "Unknown command" not in (probe.stderr or ""):
        # shell input motionevent 通道可用（这次 DOWN 已经真实执行了，直接接着走）。
        time.sleep(hold_s)
        for i in range(1, args.steps + 1):
            ix = round(x1 + (x2 - x1) * i / args.steps)
            iy = round(y1 + (y2 - y1) * i / args.steps)
            shell(f"input motionevent MOVE {ix} {iy}")
            time.sleep(step_s)
        shell(f"input motionevent UP {x2} {y2}")
        print(f"[longdrag] (shell 通道) ({x1},{y1}) 按住 {args.hold_ms}ms → 分{args.steps}段"
              f"（每段≥{int(step_s * 1000)}ms）拖至 ({x2},{y2})，已松手")
        return

    dev = _u2_device_soft()
    if dev is None:
        sys.exit(f"[longdrag] 这台设备的 `input` 不支持 motionevent 子命令（常见于 Android 10 以下"
                  f"机型，实测 OPPO CPH2015/Android 9 会报 \"Unknown command: motionevent\"），"
                  f"且 uiautomator2 也连不上：{(probe.stderr or '').strip()}\n"
                  f"请先 `pip install uiautomator2` 并确认 `python3 -c \"import uiautomator2 as u2; "
                  f"u2.connect('{SERIAL}')\"` 能成功连接（首次会自动往设备装 atx 常驻组件）——"
                  f"这是目前唯一能在这类老设备上稳定触发长按拖拽的通道，回退不了。")
    dev.touch.down(x1, y1)
    time.sleep(hold_s)
    for i in range(1, args.steps + 1):
        ix = round(x1 + (x2 - x1) * i / args.steps)
        iy = round(y1 + (y2 - y1) * i / args.steps)
        dev.touch.move(ix, iy)
        time.sleep(step_s)
    dev.touch.up(x2, y2)
    print(f"[longdrag] (u2 兜底通道，本机 input 不支持 motionevent) ({x1},{y1}) 按住 "
          f"{args.hold_ms}ms → 分{args.steps}段（每段≥{int(step_s * 1000)}ms）拖至 "
          f"({x2},{y2})，已松手")


def _runas_prefix():
    return f"run-as {PKG}"


def cmd_db(args):
    """run-as cat 把 sqlite 文件拉出来，并用本地 sqlite3 dump 成文本（可读、可 diff）。"""
    case = need_case(args)
    if not DB:
        sys.exit("config 未填 db_name。")
    d = evid_dir(case, "db")
    local_db = d / f"{args.label}.db"
    r = adb("shell", f"{_runas_prefix()} cat databases/{DB}", stdout_file=str(local_db))
    if r.returncode != 0 or local_db.stat().st_size == 0:
        sys.exit(f"[db] 导出失败（App 是否 debuggable？run-as 需要可调试包）：{r.stderr.decode(errors='replace') if r.stderr else ''}")
    # 本地 dump 成文本
    dump = subprocess.run(["sqlite3", str(local_db), ".dump"], capture_output=True, text=True)
    (d / f"{args.label}.sql").write_text(dump.stdout)
    print(f"[db] {local_db}  +  {args.label}.sql（{len(dump.stdout.splitlines())} 行）")


def cmd_sql(args):
    """在设备上直接跑 SQL（需要设备自带 sqlite3）。用于快速断言，不落文件。"""
    if not DB:
        sys.exit("config 未填 db_name。")
    remote = f"{_runas_prefix()} sqlite3 databases/{DB} {shlex.quote(args.query)}"
    r = shell(remote)
    print(r.stdout or r.stderr)


def cmd_seed(args):
    """把 .sql 文件里的语句灌进 App 的 sqlite —— 构造前置态，免去手点。"""
    if not DB:
        sys.exit("config 未填 db_name。")
    sqlfile = pathlib.Path(args.file)
    if not sqlfile.exists():
        sys.exit(f"找不到 seed 文件：{sqlfile}")
    sql = sqlfile.read_text()
    remote = f"{_runas_prefix()} sqlite3 databases/{DB} {shlex.quote(sql)}"
    r = shell(remote)
    print(r.stdout or "[seed] 执行完成。")
    if r.stderr:
        print(r.stderr, file=sys.stderr)


def cmd_sp(args):
    """拉 shared_prefs 目录 —— 验证开关位 / bitmask 副作用。"""
    case = need_case(args)
    d = evid_dir(case, "sp") / args.label
    d.mkdir(parents=True, exist_ok=True)
    listing = shell(f"{_runas_prefix()} ls shared_prefs").stdout
    for fn in listing.split():
        fn = fn.strip()
        if fn.endswith(".xml"):
            adb("shell", f"{_runas_prefix()} cat shared_prefs/{fn}", stdout_file=str(d / fn))
    print(f"[sp] 已导出 shared_prefs → {d}")


def _app_pid():
    r = shell(f"pidof {PKG}")
    parts = (r.stdout or "").strip().split()
    return parts[0] if parts else ""


def cmd_logscan(args):
    """抓 logcat 崩溃/异常信号，存证。按 App PID 过滤，排除系统进程噪音。空 = 无崩溃。"""
    case = need_case(args)
    out = evid_dir(case, "logs") / f"{args.label}-crash-scan.txt"
    pid = _app_pid()
    if pid:
        r = adb("logcat", "-d", f"--pid={pid}", capture=True)
        scope = f"pid={pid}"
    else:
        # App 未运行（可能刚被崩溃杀掉）：退化为全局扫，但只留提及本包的行
        r = adb("logcat", "-d", capture=True)
        scope = "全局(App未运行,退化)"
    KW = ("FATAL", "ANR", "AndroidRuntime", "SQLiteException", "NativeCrash")
    # 噪音排除：OPPO/ColorOS 的 `D View: [ANR Warning]onMeasure/onLayout time too long` 是 ROM
    # 自带的布局耗时 debug 日志（D 级、每次滑列表都刷一堆），不是 ANR。带 "ANR" 关键词直接命中，
    # 会让所有固化脚本的 `logscan 命中 → FAILED=1` 在慢设备上无脑变红，把真崩溃淹掉
    # （2026-07-29 oppo a31 RING-LIB-01 真机踩到：21 条命中全是这个）。
    EXCL = ("[ANR Warning]",)
    hits = [ln for ln in r.stdout.splitlines()
            if any(k in ln for k in KW) and not any(x in ln for x in EXCL)
            and (pid or PKG in ln)]
    out.write_text("\n".join(hits))
    print(f"[logscan] {scope}，{len(hits)} 条命中 → {out}")
    _append_evidence(case, args.label, "logs", out,
                     assertion=f"logscan {scope}，{len(hits)} 条崩溃/异常命中",
                     result=("有崩溃/异常" if hits else "无崩溃"))
    if hits:
        print("\n".join(hits[:20]))


def _field(row, name):
    """从 `content query` 输出的一行里取字段值（如 `_size=0`），取不到返回 None。"""
    m = re.search(rf"\b{re.escape(name)}=([^,]*)", row)
    return m.group(1).strip() if m else None


# 另存为弹窗「格式」下拉的显示名 → mime_type 里应出现的关键字（不完整，遇到新格式按 mime_type 实测结果补）。
FORMAT_MIME_HINTS = {
    "MP3": "mpeg", "M4A": "mp4", "M4R": "mp4", "WAV": "wav",
    # AAC 音频常见被封进 MP4/M4A 容器（mime_type=audio/mp4），不是独立的 audio/aac；
    # 实测 MP3Cutter 另存为选「AAC」格式导出的产物 mime_type 就是 audio/mp4（2026-07-21，
    # CUT-FMT-01 真机跑到），按 mime_type 单一字符串猜格式时曾误判成"格式不一致"，
    # 实际文件名后缀/大小/时长都对，只是容器 mime 与编解码器名不是一一对应——两个 hint
    # 命中任一个都算一致，别只留 "aac" 单值。
    "AAC": ("aac", "mp4"), "FLAC": "flac", "OGG": "ogg", "WMA": "wma",
}


def _ffprobe_cross_check(row, mediastore_dur_s, args, verify_format=False):
    """pull row对应的_data到本地临时文件，用宿主机ffprobe解出真实格式、duration/bit_rate/
    sample_rate，与MediaStore的duration字段、以及可选的 --expect-format/--expect-bitrate-kbps/
    --expect-sample-rate/--expect-suffix 交叉核对。返回
    (extra文案, fail_msg或None, format_ok或None)；宿主机没装ffprobe/_data取不到/
    pull失败时打印警告并返回None（不让整条output-check因本地依赖缺失而失败）。
    MediaStore 本身没有比特率/采样率字段（BITRATE 列 API 30+才有且不一定准），只能靠这里的
    ffprobe 交叉核对——用于「另存为」弹窗里比特率/格式可由用户选择的场景（裁剪/转换模块），
    验证产物真实值是否等于选择值，而不只是 UI 回显文案。"""
    if not shutil.which("ffprobe"):
        print("[output-check] ⚠ 宿主机未装 ffprobe（brew install ffmpeg），跳过真实时长/比特率/采样率交叉核对")
        return None
    data_path = _field(row, "_data")
    if not data_path:
        print("[output-check] ⚠ 该行没有 _data 路径，跳过 ffprobe 交叉核对")
        return None
    tmp = pathlib.Path(f"/tmp/adbkit-ffprobe-{os.getpid()}{pathlib.Path(data_path).suffix}")
    try:
        r = adb("pull", data_path, str(tmp))
        if r.returncode != 0 or not tmp.exists():
            print(f"[output-check] ⚠ pull {data_path} 失败，跳过 ffprobe 交叉核对")
            return None
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "format=format_name,duration:stream=codec_name,sample_rate,bit_rate",
             "-of", "default=noprint_wrappers=1", str(tmp)],
            capture_output=True, text=True)
        out = (p.stdout or "").strip()
        if not out:
            print(f"[output-check] ⚠ ffprobe 解析 {data_path} 失败：{(p.stderr or '').strip()[:200]}")
            return None
        vals = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals.setdefault(k.strip(), v.strip())

        note, fail, format_ok = "", None, None

        # MediaStore 的 mime_type 并不总可信：华为 EVA-AL10 / Android 8.0 会把设备上所有
        # 原生 FLAC（包括系统预装音乐）登记成 audio/quicktime。--expect-format 在 MIME
        # 不匹配时会自动走到这里，以文件实体的容器/音频编码作为兜底判据；不能把
        # audio/quicktime 直接加入 FLAC 的 MIME 白名单，否则真 QuickTime 伪装成 .flac
        # 也会被放过。对现有 MP3/AAC/FLAC/WAV/OGG，预期格式名都能在 format_name 或
        # codec_name 里命中（AAC-in-MP4 也会由 codec_name=aac 命中）。
        if verify_format and getattr(args, "expect_format", None):
            expected = args.expect_format.lower()
            format_name = (vals.get("format_name") or "").lower()
            codec_name = (vals.get("codec_name") or "").lower()
            actual = f"format_name={format_name or '空'}, codec_name={codec_name or '空'}"
            format_ok = bool(format_name or codec_name) and (
                expected in format_name or expected in codec_name)
            verdict = "一致" if format_ok else "不一致"
            note += (f"；ffprobe真实格式{verdict}（预期={args.expect_format!r}，{actual}）")
            print(f"[output-check] {'✓' if format_ok else '✗'} ffprobe真实格式{verdict}："
                  f"预期={args.expect_format!r}，{actual}")
            if not format_ok:
                fail = fail or (
                    f"[output-check] ✗ 产物真实格式与预期不一致："
                    f"预期={args.expect_format!r}，{actual}")

        real_s = vals.get("duration")
        if real_s and real_s != "N/A":
            real_ms = int(round(float(real_s) * 1000))
            ms_ms = int(mediastore_dur_s)
            diff = abs(real_ms - ms_ms)
            ok = diff <= args.tolerance_ms
            verdict = "一致" if ok else "不一致"
            note += (f"；ffprobe真实时长交叉核对{verdict}（ffprobe={real_ms}ms vs "
                     f"MediaStore duration={ms_ms}ms，差{diff}ms，容忍{args.tolerance_ms}ms）")
            print(f"[output-check] {'✓' if ok else '✗'} ffprobe真实时长交叉核对{verdict}："
                  f"ffprobe={real_ms}ms vs MediaStore duration={ms_ms}ms（差{diff}ms）")
            if not ok:
                fail = fail or (
                    f"[output-check] ✗ MediaStore duration与ffprobe真实时长不一致："
                    f"MediaStore={ms_ms}ms vs ffprobe={real_ms}ms（差{diff}ms，容忍{args.tolerance_ms}ms）")
        else:
            print(f"[output-check] ⚠ ffprobe 未解出 duration，跳过时长交叉核对")

        if getattr(args, "expect_bitrate_kbps", None) is not None:
            bit_rate_s = vals.get("bit_rate")
            if bit_rate_s and bit_rate_s != "N/A":
                real_kbps = int(round(int(bit_rate_s) / 1000))
                diff = abs(real_kbps - args.expect_bitrate_kbps)
                tol = args.bitrate_tolerance_kbps
                ok = diff <= tol
                verdict = "一致" if ok else "不一致"
                note += (f"；ffprobe真实比特率{verdict}（ffprobe={real_kbps}kbps vs "
                         f"预期{args.expect_bitrate_kbps}kbps，差{diff}kbps，容忍{tol}kbps）")
                print(f"[output-check] {'✓' if ok else '✗'} ffprobe真实比特率{verdict}："
                      f"ffprobe={real_kbps}kbps vs 预期{args.expect_bitrate_kbps}kbps（差{diff}kbps）")
                if not ok:
                    fail = fail or (
                        f"[output-check] ✗ 产物真实比特率与预期不一致："
                        f"ffprobe={real_kbps}kbps vs 预期{args.expect_bitrate_kbps}kbps"
                        f"（差{diff}kbps，容忍{tol}kbps）")
            else:
                print("[output-check] ⚠ ffprobe 未解出 bit_rate，跳过比特率交叉核对")
                fail = fail or "[output-check] ✗ 要求校验比特率但 ffprobe 未解出 bit_rate（产物可能损坏或格式不含该字段）"

        if getattr(args, "expect_sample_rate", None) is not None:
            sr_s = vals.get("sample_rate")
            if sr_s and sr_s != "N/A":
                real_sr = int(sr_s)
                ok = real_sr == args.expect_sample_rate
                verdict = "一致" if ok else "不一致"
                note += f"；ffprobe真实采样率{verdict}（ffprobe={real_sr}Hz vs 预期{args.expect_sample_rate}Hz）"
                print(f"[output-check] {'✓' if ok else '✗'} ffprobe真实采样率{verdict}："
                      f"ffprobe={real_sr}Hz vs 预期{args.expect_sample_rate}Hz")
                if not ok:
                    fail = fail or (
                        f"[output-check] ✗ 产物真实采样率与预期不一致："
                        f"ffprobe={real_sr}Hz vs 预期{args.expect_sample_rate}Hz")
            else:
                print("[output-check] ⚠ ffprobe 未解出 sample_rate，跳过采样率交叉核对")
                fail = fail or "[output-check] ✗ 要求校验采样率但 ffprobe 未解出 sample_rate（产物可能损坏或格式不含该字段）"

        if getattr(args, "expect_suffix", None):
            real_suffix = pathlib.Path(data_path).suffix.lstrip(".").lower()
            expect_suffix = args.expect_suffix.lstrip(".").lower()
            ok = real_suffix == expect_suffix
            verdict = "一致" if ok else "不一致"
            note += f"；产物文件后缀{verdict}（实际=.{real_suffix} vs 预期=.{expect_suffix}）"
            print(f"[output-check] {'✓' if ok else '✗'} 产物文件后缀{verdict}："
                  f"实际=.{real_suffix} vs 预期=.{expect_suffix}")
            if not ok:
                fail = fail or (
                    f"[output-check] ✗ 产物文件后缀与预期不一致："
                    f"实际=.{real_suffix} vs 预期=.{expect_suffix}")

        return (note, fail, format_ok)
    finally:
        tmp.unlink(missing_ok=True)


def cmd_output_check(args):
    """查 MediaStore 里最新的音频文件，独立验证"输出确实生成"（非 debug 包读不了 DB 时的黑盒断言）。
    --expect <子串>：断言最新文件名含该串，不含则 exit 非0。
    带 _data（设备端真实文件路径），方便证据里直接给出可在设备上核对的绝对路径，不只是 MediaStore 元数据。
    --expect 命中后默认还会做一层完整性检查（_size>0 且 duration 非空/非0）——只看文件名存在
    抓不住"文件生成了但是空壳/损坏"这类静默失败（BUG-CUT-EDGE-01 就是这样：文件名、日期都正常，
    _size=0/duration=NULL）。确实需要断言"应该是空文件"的场景用 --allow-empty 跳过这层检查。
    --expect-duration-ms <N>：进一步跟另一个独立来源量到的时长（比如编辑器选区、结果页显示）做
    交叉核对，|实际-预期|<=--tolerance-ms（默认100ms，容忍编码取整误差）才算一致，结论直接写进
    这行证据的断言里——不然"完整性通过"这种话只证明"文件不是空壳"，证明不了"时长对不对"。
    --expect-format <格式名>：先跟另存为弹窗里读到的格式（如 format_text="MP3"）交叉核对
    mime_type；若 MediaStore MIME 不匹配，自动 pull 产物并以 ffprobe 的真实容器/编码兜底，
    防止厂商 ROM 错标 MIME 造成误判，同时仍能抓住"保存框显示MP3，落盘却是别的格式"。
    --ffprobe：pull 最新产物到本地，用宿主机 ffprobe 解出真实音频流 duration，跟 MediaStore 的
    duration 字段交叉核对（容忍 --tolerance-ms）。MediaStore 完整性检查只能测"是不是空壳"
    （_size>0/duration非空），测不出"_size>0 但 MediaStore 记录的时长本身就是错的"这类静默
    元数据失真——2026-07-22 真机实测踩到过：CUT-EDGE-01（M4A裁剪转存AAC）MediaStore
    duration=38383ms，但播放页显示00:34、ffprobe解出的真实时长34957ms，相差3.4s（P2，
    见 issues.csv 里对应的 BUG 行）。需要宿主机装 ffprobe（brew install ffmpeg），没装则
    打印警告并跳过，不让整条 output-check 因为缺本地依赖直接失败。
    --expect-bitrate-kbps/--expect-sample-rate/--expect-suffix：MediaStore 没有采样率字段、
    比特率字段（BITRATE 列 API 30+才有且不一定准），查不出"另存为/转换设置弹窗里选的比特率、
    采样率、格式是否真的落到产物里"——这三个参数会自动触发跟 --ffprobe 一样的 pull+ffprobe
    流程（不需要另外加 --ffprobe），比对 ffprobe 解出的真实 bit_rate/sample_rate 与产物文件
    后缀。仅用于「另存为」弹窗比特率/格式可由用户改选的场景（裁剪/格式转换模块），其余产物
    格式固定的模块不需要传这三个参数。"""
    proj = "_display_name:_size:duration:date_added:_data:mime_type"
    uri = "content://media/external/audio/media"
    r = shell(f'content query --uri {uri} --projection {proj} --sort "date_added DESC"')
    rows = [l.strip() for l in (r.stdout or "").splitlines() if l.strip().startswith("Row:")]
    if not rows:
        sys.exit("[output-check] MediaStore 没查到音频，或 content 命令不可用。")
    top = rows[: args.n]
    for l in top:
        print(" ", l[:160])

    extra, fail_msg, ffprobe_used = "", None, False
    if args.expect:
        newest = rows[0]
        if args.expect not in newest:
            fail_msg = f"[output-check] ✗ 最新音频不含 {args.expect!r}：{newest[:140]}"
        else:
            print(f"[output-check] ✓ 最新音频含 {args.expect!r}")
            if not args.allow_empty:
                size_s, dur_s = _field(newest, "_size"), _field(newest, "duration")
                size = int(size_s) if size_s and size_s.lstrip("-").isdigit() else 0
                dur_ok = dur_s not in (None, "NULL", "0")
                problems = [f"_size={size_s}"] if size <= 0 else []
                if not dur_ok:
                    problems.append(f"duration={dur_s}")
                if problems:
                    fail_msg = f"[output-check] ✗ 文件存在但疑似空壳/损坏（{', '.join(problems)}）：{newest[:140]}"
                else:
                    print(f"[output-check] ✓ 完整性检查通过（_size={size_s}, duration={dur_s}）")
                    if args.expect_duration_ms is not None:
                        actual_ms = int(dur_s)
                        diff = abs(actual_ms - args.expect_duration_ms)
                        ok = diff <= args.tolerance_ms
                        verdict = "一致" if ok else "不一致"
                        extra = f"；与预期时长{args.expect_duration_ms}ms对比{verdict}（实际{actual_ms}ms，差{diff}ms，容忍{args.tolerance_ms}ms）"
                        print(f"[output-check] {'✓' if ok else '✗'} 时长对比{verdict}：实际{actual_ms}ms vs 预期{args.expect_duration_ms}ms（差{diff}ms）")
                        if not ok:
                            fail_msg = fail_msg or f"[output-check] ✗ 时长与预期不一致：实际{actual_ms}ms vs 预期{args.expect_duration_ms}ms（差{diff}ms，容忍{args.tolerance_ms}ms）"
                    mime_format_error = None
                    if args.expect_format:
                        mime = (_field(newest, "mime_type") or "").lower()
                        hint = FORMAT_MIME_HINTS.get(args.expect_format.upper(), args.expect_format.lower())
                        hints = (hint,) if isinstance(hint, str) else hint
                        ok = any(h in mime for h in hints)
                        if ok:
                            extra += f"；与预期格式{args.expect_format!r}对比一致（实际mime_type={mime or '空'}）"
                            print(f"[output-check] ✓ 格式对比一致：预期{args.expect_format!r} vs 实际mime_type={mime or '空'}")
                        else:
                            mime_format_error = (f"[output-check] ✗ MediaStore MIME与预期格式不一致："
                                                 f"预期{args.expect_format!r} vs 实际mime_type={mime or '空'}")
                            extra += (f"；MediaStore MIME异常（预期={args.expect_format!r}，"
                                      f"实际={mime or '空'}），转ffprobe核验实体格式")
                            print(f"[output-check] ⚠ MediaStore MIME与预期格式不一致："
                                  f"预期{args.expect_format!r} vs 实际mime_type={mime or '空'}；"
                                  "转用ffprobe核验真实容器/编码")

                    needs_ffprobe = (args.ffprobe or args.expect_bitrate_kbps is not None
                                      or args.expect_sample_rate is not None or args.expect_suffix
                                      or mime_format_error is not None)
                    if needs_ffprobe:
                        ffprobe_note = _ffprobe_cross_check(
                            newest, dur_s, args, verify_format=mime_format_error is not None)
                        if ffprobe_note:
                            ffprobe_used = True
                            extra += ffprobe_note[0]
                            if ffprobe_note[1]:
                                fail_msg = fail_msg or ffprobe_note[1]
                            # MIME 异常只有在 ffprobe 明确确认真实格式一致时才豁免；ffprobe
                            # 缺字段/判不一致都不能靠文件后缀蒙混过关。
                            if mime_format_error and ffprobe_note[2] is not True:
                                fail_msg = fail_msg or mime_format_error
                        elif mime_format_error:
                            fail_msg = fail_msg or (mime_format_error + "；ffprobe未能完成真实格式兜底核验")

    if args.case:
        oc_out = evid_dir(args.case, "logs") / "output-check.txt"
        oc_out.write_text("\n".join(rows[: args.n]))
        evid_type = "MediaStore+ffprobe" if (args.ffprobe or args.expect_bitrate_kbps is not None
                                              or args.expect_sample_rate is not None or args.expect_suffix
                                              or ffprobe_used) else "MediaStore"
        _append_evidence(args.case, "output-check", evid_type, oc_out,
                         assertion=(f"最新产物: {rows[0][:160]}{extra}" if rows else ""),
                         result="失败" if fail_msg else "通过")
    if fail_msg:
        sys.exit(fail_msg)


def cmd_privls(args):
    """列出 App 私有存储（内部 files/ 经 run-as + 外部 app 专属目录）。
    用于验证"下载/输出落在私有目录而非 MediaStore"的场景：下载前后各跑一次，diff 出新文件。"""
    sub = args.path
    internal = shell(f"run-as {PKG} ls -Rl {sub}").stdout
    ext_path = f"/sdcard/Android/data/{PKG}"
    external = shell(f"ls -Rl {ext_path}").stdout
    out = (f"== 内部私有 (run-as {sub}) ==\n{internal}\n"
           f"== 外部 app 目录 ({ext_path}) ==\n{external}")
    print(out)
    if args.case:
        d = evid_dir(args.case, "private")
        (d / f"{args.label}.txt").write_text(out)
        print(f"[privls] 已存 {d / (args.label + '.txt')}", file=sys.stderr)


def cmd_alarm(args):
    """dumpsys alarm 过滤本包 —— 验证提醒是否真的排程/取消。"""
    case = need_case(args)
    out = evid_dir(case, "logs") / f"{args.label}-alarm.txt"
    r = shell(f"dumpsys alarm | grep {PKG}")
    out.write_text(r.stdout)
    print(f"[alarm] → {out}")
    print(r.stdout)


def cmd_attach(args):
    """把一份现成的文本（--from 文件 或 stdin）落进本 attempt 的证据目录并登记成证据行。

    给「不是 adbkit 自己采的、但同样该进证据链」的产物用——目前唯一调用方是 run_flow.py，
    把固化脚本整份流程日志（桌面壳「实时过程」里那些 log 行）落成 logs/99-run-log.txt。
    没有这一步，失败根因（脚本里 log 出来的「严重异常：…」这类）只活在当次运行窗口里，
    跑完/换页就没了，「证据」tab 只剩截图+断言，看不出为什么判失败。
    落哪个目录、attempt 段怎么分、evidence.csv 怎么写，全走 adbkit 这套（evid_dir +
    _append_evidence），调用方不要自己拼 evidence 路径，免得两处规则漂移。
    按字节读写，不解码——flow 脚本在 LC_ALL=C 下把 UTF-8 当不透明字节透传，偶发坏字节
    走文本模式会抛 UnicodeDecodeError（同 run_flow tee / Rust pump 的教训）。"""
    case = need_case(args)
    data = pathlib.Path(args.src).read_bytes() if args.src else sys.stdin.buffer.read()
    out = evid_dir(case, args.sub) / f"{args.name}.{args.ext}"
    out.write_bytes(data)
    print(f"[attach] {len(data)} 字节 → {out}")
    _append_evidence(case, args.name, args.etype, out, assertion=args.note, result=args.result)


def build_parser():
    p = argparse.ArgumentParser(description="adbkit —— ADB 封装工具层")
    p.add_argument("--case", help="当前用例 ID，证据归到该用例目录")
    p.add_argument("--serial", help="目标设备序列号（多设备/矩阵跑必传；单设备在线时可省，adb 自动选中那台）")
    p.add_argument("--dump-backend", dest="dump_backend", choices=["shell", "u2"], default=None,
                   help="UI dump 后端，覆盖 target.json 的 dump_backend：shell(纯adb,零依赖) / u2(uiautomator2,需装atx,整轮约快2倍)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices").set_defaults(fn=cmd_devices)
    sub.add_parser("launch").set_defaults(fn=cmd_launch)
    sub.add_parser("reset").set_defaults(fn=cmd_reset)

    s = sub.add_parser("ui"); s.add_argument("name")
    s.add_argument("--cache", dest="cache_screen", default=None,
                   help="缓存槽名，默认用 <name>（不传就自动按 step 名存进 .dumpcache，供固化脚本 --from-cache 复用）")
    s.add_argument("--field", dest="fields", action="append", default=[],
                   help="按 resource-id 后缀取 text 属性，打印 FIELD:<name>=<value>（可重复，给了就不再打印整份XML）")
    s.set_defaults(fn=cmd_ui)
    s = sub.add_parser("shot"); s.add_argument("name")
    s.add_argument("note", nargs="?", default="", help="这步的一句话说明，写进证据断言列（不用精细，如「进入选择音频列表」）")
    s.add_argument("--result", dest="shot_result", default="通过", help="这步结果，默认「通过」（截到图=走到了）；失败分支截图传「失败/需复核」")
    s.add_argument("--used-dump", dest="used_dump", action="store_true",
                   help="这条 note 断言引用了 ui dump 里的数据（比如控件文本里的精确数值），不是纯看截图写的——"
                        "证据类型登记为 screenshots+UI XML。由调用方（执行大脑/固化脚本作者）显式声明，"
                        "不按文件是否存在猜，因为「dump 有没有喂给判断」只有写断言的人自己知道")
    s.add_argument("--assert-text", dest="assert_text", action="append", default=[], metavar="文案",
                   help="真实门控：该文案/描述(text 或 content-desc 子串)必须在屏，本步才记「通过」，可重复。"
                        "任一没命中→记「失败」并非0退出。首页/结果页断言应挂本项，别让「通过」纯靠截到图。")
    s.add_argument("--assert-gone", dest="assert_gone", action="append", default=[], metavar="文案",
                   help="真实门控：该文案/描述不该在屏（如广告残留标志），出现则记失败，可重复。"
                        "注意 WebView 插屏内容不进 uiautomator 树，对其为盲区——广告兜底应优先用 --assert-text 断言首页控件在屏。")
    s.add_argument("--assert-timeout", dest="assert_timeout", type=float, default=0.0,
                   help="--assert-text 轮询等待秒数(默认0=单次即判)，给首页控件慢一拍出现留余量")
    s.add_argument("--assert-fail-result", dest="assert_fail_result", default="失败",
                   help="断言不成立时写入结果列的判定词(默认「失败」；词表见 case_result.py：通过/失败/阻塞/覆盖缺口/需复核)")
    s.set_defaults(fn=cmd_shot)
    s = sub.add_parser("tap"); s.add_argument("x"); s.add_argument("y"); s.set_defaults(fn=cmd_tap)
    # 按选择器点击：坐标从当前设备 UI 树现算，天然跨分辨率
    for name, fn in (("tapid", cmd_tapid), ("taptext", cmd_taptext), ("tapdesc", cmd_tapdesc)):
        s = sub.add_parser(name)
        s.add_argument("value")
        s.add_argument("--index", type=int, default=0, help="多个匹配时点第几个(默认0)")
        s.add_argument("--partial", action="store_true", help="子串匹配而非精确")
        s.add_argument("--nocase", action="store_true",
                       help="大小写不敏感匹配，治 Android 按钮 textAllCaps 渲染（控件实际text全大写，"
                            "如'ALLOW'）跟多语言译文表正常大小写（如'Allow'）对不上的坑")
        s.add_argument("--from", dest="from_xml", default=None, help="从已有 UI dump(xml) 定位，省去重新 dump")
        s.add_argument("--from-cache", dest="from_cache", default=None,
                       help="按 screen_id 查 .dumpcache；命中则免 dump，未命中则活 dump 并顺手写入该缓存槽")
        s.add_argument("--timeout", type=float, default=0.0, help="找不到时轮询等待秒数(默认0=单次)")
        s.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒(默认0.5)")
        s.set_defaults(fn=fn)
    s = sub.add_parser("longpress"); s.add_argument("x"); s.add_argument("y")
    s.add_argument("--hold-ms", type=int, default=800, dest="hold_ms", help="按住多久再松手，毫秒(默认800)")
    s.set_defaults(fn=cmd_longpress)
    # 按选择器长按：同 tapid/taptext/tapdesc 那套定位参数，外加按住时长
    for name, fn in (("longpressid", cmd_longpressid), ("longpresstext", cmd_longpresstext),
                     ("longpressdesc", cmd_longpressdesc)):
        s = sub.add_parser(name)
        s.add_argument("value")
        s.add_argument("--index", type=int, default=0, help="多个匹配时点第几个(默认0)")
        s.add_argument("--partial", action="store_true", help="子串匹配而非精确")
        s.add_argument("--nocase", action="store_true", help="大小写不敏感匹配")
        s.add_argument("--from", dest="from_xml", default=None, help="从已有 UI dump(xml) 定位，省去重新 dump")
        s.add_argument("--from-cache", dest="from_cache", default=None,
                       help="按 screen_id 查 .dumpcache；命中则免 dump，未命中则活 dump 并顺手写入该缓存槽")
        s.add_argument("--timeout", type=float, default=0.0, help="找不到时轮询等待秒数(默认0=单次)")
        s.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒(默认0.5)")
        s.add_argument("--hold-ms", type=int, default=800, dest="hold_ms", help="按住多久再松手，毫秒(默认800)")
        s.set_defaults(fn=fn)
    s = sub.add_parser("find")
    s.add_argument("by", choices=["id", "text", "desc"])
    s.add_argument("value")
    s.add_argument("--partial", action="store_true")
    s.add_argument("--from", dest="from_xml", default=None, help="从已有 UI dump(xml) 定位")
    s.add_argument("--from-cache", dest="from_cache", default=None, help="按 screen_id 查 .dumpcache 定位")
    s.set_defaults(fn=cmd_find)
    s = sub.add_parser("bounds", help="打印控件(或其第N个子节点)的 bounds/center，机器可读，供固化脚本现算坐标")
    s.add_argument("by", choices=["id", "text", "desc"])
    s.add_argument("value")
    s.add_argument("--index", type=int, default=0, help="多个匹配时取第几个(默认0)")
    s.add_argument("--child", default=None,
                   help="取命中节点的第N个子节点的 bounds（0起）；也接受多级路径如 2,0,1（逐级下钻）。"
                        "canvas 自绘、没有 resource-id 的控件（如波形 View）、以及 id/text/desc 全空的"
                        "图标按钮（如某些页的返回箭头）只能这么定位；额外打印 PARENT_BOUNDS 供做包含性校验")
    s.add_argument("--partial", action="store_true")
    s.add_argument("--from", dest="from_xml", default=None, help="从已有 UI dump(xml) 定位，省去重新 dump")
    s.add_argument("--from-cache", dest="from_cache", default=None,
                   help="按 screen_id 查 .dumpcache；命中则免 dump（配合 `ui <step>` 顺手种的缓存，"
                        "保证算坐标用的就是落进证据目录那一份 XML），未命中则活 dump 并写入该槽")
    s.add_argument("--timeout", type=float, default=0.0, help="找不到时轮询等待秒数(默认0=单次)")
    s.add_argument("--interval", type=float, default=0.5, help="轮询间隔秒(默认0.5)")
    s.set_defaults(fn=cmd_bounds)
    s = sub.add_parser("nodes", help="当前屏 UI 树输出成 JSON 节点表（含每个候选选择器的全树匹配数），供录制器/桌面壳消费")
    s.add_argument("--cache", dest="cache_screen", default=None,
                   help="同 ui：顺手把这次 dump 写进 .dumpcache 缓存槽")
    s.add_argument("--skip-pkg", dest="skip_pkg", action="append", default=[],
                   help="整包排除该 package 的节点（可重复），排除发生在统计匹配数之前。"
                        "典型用法 --skip-pkg com.android.systemui：u2 后端会 dump 所有窗口、"
                        "带进一堆状态栏节点，排掉后两后端对 App 控件的视图对齐（见 decisions #30）")
    s.set_defaults(fn=cmd_nodes)

    s = sub.add_parser("waitfor")
    s.add_argument("by", choices=["id", "text", "desc"])
    s.add_argument("value")
    s.add_argument("--partial", action="store_true")
    s.add_argument("--cache", dest="cache_screen", default=None,
                   help="命中后把这次 dump 存进 .dumpcache/<screen_id>，供紧接着的 tapid/taptext --from-cache 复用")
    s.add_argument("--timeout", type=float, default=8.0, help="最长等待秒(默认8)")
    s.add_argument("--interval", type=float, default=0.5)
    s.set_defaults(fn=cmd_waitfor)
    s = sub.add_parser("dismiss")
    s.add_argument("value", help="弹窗标志元素(默认按 id 子串匹配)")
    s.add_argument("--by", choices=["id", "text", "desc"], default="id")
    s.add_argument("--x", type=int, default=540)
    s.add_argument("--y", type=int, default=240)
    s.set_defaults(fn=cmd_dismiss)
    sub.add_parser("focus").set_defaults(fn=cmd_focus)
    s = sub.add_parser("sweep")
    s.add_argument("--rules", default=None, help="规则库路径，默认 config/ad_rules.json")
    s.add_argument("--only", default=None, help="只跑这些规则 id（逗号分隔），调试单条用")
    s.add_argument("--rounds", type=int, default=8, help="最多扫几轮（每轮最多点一个，默认8）")
    s.add_argument("--interval", type=float, default=1.0, help="轮间隔秒（默认1.0，留给广告倒计时/跳过按钮出现）")
    s.add_argument("--patience", type=int, default=2, help="连续几轮无命中即收工（默认2，界面已干净时快速退出）")
    s.add_argument("--dry-run", action="store_true", help="只报命中不真点，用于核对规则")
    s.set_defaults(fn=cmd_sweep)
    s = sub.add_parser("text"); s.add_argument("value")
    s.add_argument("--assert-typed", action="store_true",
                    help="打完后校验原文是否原样出现在当前 UI 树里，不是就报错阻断（防输入法联想乱码，见 cmd_text 注释）")
    s.set_defaults(fn=cmd_text)
    s = sub.add_parser("key"); s.add_argument("code"); s.set_defaults(fn=cmd_key)
    s = sub.add_parser("swipe")
    for a in ("x1", "y1", "x2", "y2"):
        s.add_argument(a)
    s.add_argument("ms", nargs="?", default="300"); s.set_defaults(fn=cmd_swipe)
    s = sub.add_parser("longdrag")
    for a in ("x1", "y1", "x2", "y2"):
        s.add_argument(a, type=int)
    s.add_argument("--hold-ms", type=int, default=1200, dest="hold_ms")
    s.add_argument("--duration-ms", type=int, default=600, dest="duration_ms")
    s.add_argument("--steps", type=int, default=8)
    s.set_defaults(fn=cmd_longdrag)
    s = sub.add_parser("db"); s.add_argument("label"); s.set_defaults(fn=cmd_db)
    s = sub.add_parser("sql"); s.add_argument("query"); s.set_defaults(fn=cmd_sql)
    s = sub.add_parser("seed"); s.add_argument("file"); s.set_defaults(fn=cmd_seed)
    s = sub.add_parser("sp"); s.add_argument("label"); s.set_defaults(fn=cmd_sp)
    s = sub.add_parser("privls")
    s.add_argument("path", nargs="?", default="files", help="内部私有子路径(默认 files)")
    s.add_argument("--label", default="privls", help="存证文件名(配合 --case)")
    s.set_defaults(fn=cmd_privls)
    s = sub.add_parser("logscan"); s.add_argument("label"); s.set_defaults(fn=cmd_logscan)
    s = sub.add_parser("output-check")
    s.add_argument("--expect", help="断言最新音频文件名含此子串")
    s.add_argument("--n", type=int, default=3, help="列出最近 N 个(默认3)")
    s.add_argument("--allow-empty", action="store_true",
                    help="跳过 _size>0/duration 非空的完整性检查（仅用于明确预期空/异常输出的场景）")
    s.add_argument("--expect-duration-ms", type=int, default=None, dest="expect_duration_ms",
                    help="预期时长(ms)，通常来自另一独立来源（如编辑器选区、结果页显示）算出来的值，"
                         "跟 MediaStore 实测 duration 交叉核对，结论写进这行证据的断言")
    s.add_argument("--tolerance-ms", type=int, default=100, dest="tolerance_ms",
                    help="上面那项的容忍误差(ms)，默认100（容忍编码取整误差）")
    s.add_argument("--expect-format", dest="expect_format", default=None,
                    help="预期格式(如 MP3/WAV/AAC，通常来自另存为弹窗 format_text)；先核对 mime_type，"
                         "MIME异常时自动用ffprobe真实容器/编码兜底")
    s.add_argument("--ffprobe", action="store_true",
                    help="pull最新产物到本地，用宿主机ffprobe解出真实音频流duration，与MediaStore的"
                         "duration字段交叉核对（容忍--tolerance-ms）。测MediaStore完整性检查测不出的"
                         "\"_size>0但时长元数据本身就是错的\"这类静默失真，需宿主机装ffprobe")
    s.add_argument("--expect-bitrate-kbps", type=int, default=None, dest="expect_bitrate_kbps",
                    help="预期比特率(kbps)，通常来自另存为/转换设置弹窗里读到的比特率文案，"
                         "跟ffprobe解出的产物真实bit_rate交叉核对（MediaStore没有该字段）。"
                         "传此参数会自动触发ffprobe pull，不需要另加--ffprobe")
    s.add_argument("--bitrate-tolerance-kbps", type=int, default=32, dest="bitrate_tolerance_kbps",
                    help="上面那项的容忍误差(kbps)，默认32（虽然读的是ffprobe stream级bit_rate，"
                         "已排除容器/封面图开销干扰，但AAC等编码器实际落盘比特率相对目标值仍有正常"
                         "波动，2026-07-23起从8放宽回32，见docs/decisions.md）")
    s.add_argument("--expect-sample-rate", type=int, default=None, dest="expect_sample_rate",
                    help="预期采样率(Hz)，通常来自转换设置弹窗里选择的采样率(如44100)，"
                         "跟ffprobe解出的产物真实sample_rate精确比对（MediaStore没有该字段）。"
                         "传此参数会自动触发ffprobe pull，不需要另加--ffprobe")
    s.add_argument("--expect-suffix", dest="expect_suffix", default=None,
                    help="预期文件后缀(如 mp3/aac，不带点)，跟产物_data真实后缀比对，"
                         "传此参数会自动触发ffprobe pull，不需要另加--ffprobe")
    s.set_defaults(fn=cmd_output_check)
    s = sub.add_parser("alarm"); s.add_argument("label"); s.set_defaults(fn=cmd_alarm)
    s = sub.add_parser("attach", help="把现成文本(--from 文件/stdin)落进本 attempt 证据目录并登记证据行")
    s.add_argument("name", help="步骤名，同时用作文件名（如 99-run-log）")
    s.add_argument("--from", dest="src", default=None, help="来源文件；不传则读 stdin")
    s.add_argument("--sub", default="logs", help="证据子目录（screenshots/logs/ui，默认 logs）")
    s.add_argument("--ext", default="txt", help="文件后缀，默认 txt")
    s.add_argument("--etype", default="logs", help="证据类型列，默认 logs")
    s.add_argument("--note", default="", help="写进证据断言列的一句话说明")
    s.add_argument("--result", default="", help="结果列判定词（通过/失败/阻塞/覆盖缺口/需复核）")
    s.set_defaults(fn=cmd_attach)
    return p


if __name__ == "__main__":
    args = build_parser().parse_args()
    if getattr(args, "serial", None):
        SERIAL = args.serial
    if getattr(args, "dump_backend", None):
        DUMP_BACKEND = args.dump_backend  # 覆盖 config.dump_backend
    args.fn(args)
