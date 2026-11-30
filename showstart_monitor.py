# -*- coding: utf-8 -*-
"""
秀动艺人「新演出上新」监控脚本（独立运行，可部署到 GitHub Actions / 云函数 / 常开设备）

功能：
  1. 抓取指定艺人的秀动 PC 艺人页（服务端渲染 HTML），解析每场演出
  2. 与本地状态文件对比，找出【本次新增】的演出
  3. 有新增 → 推送钉钉机器人 markdown 提醒，并更新状态；无新增 → 仅更新状态
  4. 首次运行只建立基线（记录当前全部演出），不推送

状态持久化：
  - GitHub Actions：状态文件 showstart_state.json 通过 git 提交回仓库，天然去重
  - 云函数 / 常开设备：状态文件保存在脚本同目录，需保证目录可写且持久

依赖：仅标准库（urllib / json / hmac / hashlib / base64 / re / time / os），无需安装第三方包。
运行：python showstart_monitor.py
环境变量（钉钉机器人）：DING_WEBHOOK、DING_SECRET
"""
import os
import re
import time
import json
import base64
import hashlib
import hmac
import html
import urllib.parse
import urllib.request
import concurrent.futures

# ---------------- 配置 ----------------
# 艺人列表：(页面显示名, 秀动艺人ID)
ARTISTS = [
    ("周乘羽", "17794095"),
    ("虎哥", "16807321"),
    ("龙飘飘", "8803371"),
    ("出来玩", "27693764"),
    ("艾斯凯瑞", "5435782"),
    ("极品贵公子", "3693572"),
    ("三火", "9860422"),
    ("mac", "3478074"),
    ("脆皮", "3668507"),
    ("topbarry", "8952275"),
    ("张方钊", "3424771"),
    ("Matt吕彦良", "7303871"),
    ("华云龙KLE", "4460540"),
    ("BOBBYNOPEACE", "9838654"),
    ("AIOZ", "3590193"),
    ("KEYI杨豪", "1612615"),
    ("泰格西", "9270197"),
    ("王齐铭", "1435722"),
    ("黄之仪Kyra Zilver", "21472695"),
    ("XMASwu (吴骜)", "4230349"),
    ("Mula sakee", "2967260"),
    ("THOME", "2967277"),
    ("罗言", "9255624"),
    ("Capper（张砚拙）", "592366"),
    ("kandi", "4013104"),
    ("法老Pharaoh", "339341"),
    ("艾志恒Asen", "4876767"),
    ("翁杰_Winjay", "4251211"),
    ("Rapeter吴嘉轩", "1642105"),
    ("小酷Coola", "1386641"),
    ("沧桑CangSang", "5630545"),
    ("李大奔", "636462"),
    ("Vansdaddy", "9395599"),
    ("SASIOVERLXRD", "6250524"),
    ("Vinz-T", "19653597"),
    ("谷江山V.R.M", "13787718"),
    ("高天佐Trouble.Z", "339335"),
    ("陈一豪Clear", "14051395"),
    ("Kc左元杰", "4162350"),
    ("G.G张思源", "362985"),
    ("邹沛沛", "17762099"),
    ("姜云升", "928639"),
    ("江辰", "2581035"),
    ("JinJiBeWater.隼", "3934337"),
    ("JOMO", "21039392"),
    ("连麻Swimming", "4083444"),
    ("谢帝", "18287"),
    ("YOUNG建坤（Y.O.U.N.G）", "1732729"),
    ("孟子坤", "845429"),
    ("GX高旭", "7335649"),
    ("h3R3刘清云", "1295435"),
    ("Sea Power", "21288657"),
    ("吴垚滔", "14447897"),
    ("小精灵", "936553"),
    ("李毅杰PISSY", "1869773"),
    ("蔡淇", "15336832"),
    ("张智涵", "2981947"),
    ("毛二", "19194925"),
    ("那奇沃夫", "4168141"),
    ("SHING02", "142705"),
    ("kkluv", "6402131"),
    ("功夫胖KUNGFU-PEN", "1677865"),
    ("李佳隆Jello Rio", "608826"),
    ("Bridge（布瑞吉）", "358746"),
    ("孙盛希 Shi Shi", "3120474"),
    ("GALI", "384482"),
    ("YoungCashJason", "23890744"),
]

# 状态文件（记录已见过的演出，用于去重）
# 采用「一行一条演出ID」的文本格式：多进程/多任务并发提交时 git 可以按行合并（union merge），
# 不会像 JSON 那样产生冲突导致状态丢失（状态丢失会引发重复提醒）。
STATE_FILE = os.environ.get("SHOWSTART_STATE_FILE", "showstart_state.txt")
LEGACY_STATE_FILE = os.environ.get("SHOWSTART_LEGACY_STATE_FILE", "showstart_state.json")

# 钉钉机器人凭据（从环境变量读取，不要把密钥硬编码）
DING_WEBHOOK = os.environ.get("DING_WEBHOOK", "")
DING_SECRET = os.environ.get("DING_SECRET", "")

REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
FETCH_TIMEOUT = 20
MAX_WORKERS = 20     # 并行抓取的线程数（66 位艺人并行抓，大幅缩短每轮耗时）


# ---------------- 工具函数 ----------------
def http_get(url: str, tries: int = 3) -> str:
    """抓取网页文本，失败自动重试 tries 次（间隔 2 秒）"""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=REQUEST_HEADERS)
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception:
            if i < tries - 1:
                time.sleep(2)
            else:
                raise


def clean_html(x) -> str:
    """去掉 HTML 标签、解码 HTML 实体（如 &amp;）并压缩空白"""
    if not x:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html.unescape(x))).strip()


def parse_events(html: str) -> list:
    """从艺人页 HTML 解析演出列表。
    每个演出形如 <a href="/event/<id>"...><p class="name">标题</p>...<p class="price">价格</p><p class="time">日期</p><p class="addr">场馆</p></a>
    """
    events = []
    for m in re.finditer(r'<a href="/event/(\d+)"[^>]*>(.*?)</a>', html, re.S):
        eid = m.group(1)
        inner = m.group(2)
        name = re.search(r'class="name"[^>]*>(.*?)</p>', inner, re.S)
        price = re.search(r'class="price"[^>]*>.*?¥([\d]+)', inner, re.S)
        time_ = re.search(r'class="time"[^>]*>(.*?)</p>', inner, re.S)
        addr = re.search(r'class="addr"[^>]*>(.*?)</p>', inner, re.S)
        events.append({
            "id": eid,
            "title": clean_html(name.group(1) if name else ""),
            "price": price.group(1) if price else "",
            "date": clean_html(time_.group(1) if time_ else ""),
            "venue": clean_html(addr.group(1) if addr else ""),
        })
    return events


def ding_sign(secret: str) -> tuple:
    """钉钉自定义机器人签名。返回 (timestamp, sign)"""
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    return timestamp, sign


def ding_send_markdown(text: str, title: str = "秀动新演出提醒") -> str:
    """推送 markdown 消息到钉钉。返回接口响应文本。"""
    if not (DING_WEBHOOK and DING_SECRET):
        return "未配置 DING_WEBHOOK / DING_SECRET，跳过推送"
    timestamp, sign = ding_sign(DING_SECRET)
    url = f"{DING_WEBHOOK}&timestamp={timestamp}&sign={sign}"
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": text},
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8", errors="replace")


def load_state():
    """读取「已见过演出」集合，返回 set；
    返回 None 表示需要重建基线（本轮不推送，避免误报轰炸）。"""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                ids = {ln.strip() for ln in f.read().splitlines() if ln.strip()}
            if ids:
                return ids
            print("警告：状态文件为空，将重建基线（本轮不推送）")
            return None
        except Exception as ex:
            print("警告：状态文件读取失败，将重建基线（本轮不推送）:", ex)
            return None

    # 兼容迁移：旧版本使用 showstart_state.json
    if os.path.exists(LEGACY_STATE_FILE):
        try:
            with open(LEGACY_STATE_FILE, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            ids = set(data.get("seen", []))
            if ids:
                print(f"已从旧状态文件迁移 {len(ids)} 条记录")
                return ids
        except Exception as ex:
            print("警告：旧状态文件无法读取，将重建基线（本轮不推送）:", ex)
    return None


def save_state(seen):
    """写入状态（原子替换）。一行一条，便于 git 按行合并，避免并发冲突"""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(sorted(seen)) + ("\n" if seen else ""))
    os.replace(tmp, STATE_FILE)


ALERT_FLAG = os.environ.get("SHOWSTART_ALERT_FLAG", ".showstart_alert_flag")


def alert_once(reason: str, text: str) -> None:
    """异常告警：同一个任务周期内只推一次（用工作目录里的标记文件控制），避免网站长时间故障时刷屏。
    标记文件不纳入 git（工作流只 add 状态文件与 heartbeat），任务结束自动消失。"""
    if os.path.exists(ALERT_FLAG):
        print("本任务周期内已告警过，跳过重复告警")
        return
    try:
        resp = ding_send_markdown(text, title="秀动监控异常")
        print("监控异常告警推送结果:", resp)
    except Exception as ex:
        print("监控异常告警推送失败:", ex)
    try:
        with open(ALERT_FLAG, "w", encoding="utf-8") as f:
            f.write(reason[:200])
    except Exception:
        pass


def clear_alert_flag() -> None:
    """抓取恢复正常后清除告警标记，下一次故障才能再告警一次"""
    if os.path.exists(ALERT_FLAG):
        try:
            os.remove(ALERT_FLAG)
            print("抓取已恢复正常，解除告警标记")
        except Exception:
            pass


def beijing_now() -> str:
    """当前北京时间，精确到秒（GitHub runner 时区为 UTC，统一转 +8）"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))


def build_markdown(new_events) -> str:
    """构造钉钉 markdown 文本"""
    lines = [
        "## 🎤 秀动新演出提醒",
        "",
        f"**发现时间：{beijing_now()}**",
        "",
        "以下艺人**有新的演出上新**：",
        "",
    ]
    by_artist = {}
    for name, e in new_events:
        by_artist.setdefault(name, []).append(e)
    for name, evs in by_artist.items():
        lines.append(f"**{name}**：")
        for e in evs:
            price = f"¥{e['price']}起" if e["price"] else "票价待定"
            venue = f"@{e['venue']}" if e["venue"] else ""
            lines.append(f"- [{e['title']}](https://www.showstart.com/event/{e['id']})　{e['date']}　{venue}　{price}")
        lines.append("")
    lines.append("数据来源：秀动官网（自动监控）")
    return "\n".join(lines)


def fetch_artist(name: str, aid: str):
    """并行抓取单个艺人页面并解析演出。返回 (name, events, error)"""
    url = f"https://www.showstart.com/artist/{aid}"
    try:
        html = http_get(url)
        events = parse_events(html)
        return name, events, None
    except Exception as ex:
        return name, [], f"{name}(id={aid}): {ex}"


# ---------------- 主流程 ----------------
def main():
    seen_state = load_state()
    first_run = seen_state is None
    seen = seen_state if seen_state is not None else set()

    all_records = []   # (name, e)
    new_events = []    # (name, e)
    errors = []

    # 并行抓取所有艺人页面（66 位并发 20 路，总耗时约 4 秒）
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(fetch_artist, name, aid) for name, aid in ARTISTS]
        for fut in concurrent.futures.as_completed(futures):
            name, events, err = fut.result()
            if err:
                errors.append(err)
                continue
            for e in events:
                all_records.append((name, e))
                key = f"{name}|{e['id']}"
                if key not in seen:
                    new_events.append((name, e))

    total = len(ARTISTS)
    fail_count = len(errors)
    ok_count = total - fail_count
    all_failed = total > 0 and fail_count >= total
    # 页面能打开但一场都没解析出来：多半是秀动改版导致解析规则失效，也必须告警
    structural_break = ok_count > 0 and not all_records

    if all_failed or structural_break:
        if all_failed:
            reason = "全部 %d 位艺人页面抓取失败（可能是秀动改版/反爬/网络异常）" % total
        else:
            reason = "%d 个页面抓取成功，但合计解析出 0 场演出（页面结构可能已变化）" % ok_count
        alert_text = "\n".join([
            "## ⚠️ 秀动监控异常",
            "",
            "**时间：%s**" % beijing_now(),
            "",
            reason,
            "",
            "监控任务没有停止，仍在每 30 秒重试；恢复后新演出提醒会照常推送。",
            "如果长时间不恢复，请检查秀动网页是否改版（解析规则需要更新）。",
            "",
            "（同一轮任务内最多告警一次，避免刷屏）",
        ])
        if errors:
            alert_text += "\n\n失败示例：%s" % errors[0][:200]
        alert_once(reason, alert_text)
        print("本轮异常：%s，跳过状态写入（避免把已有状态清空）" % reason)
        return 0

    clear_alert_flag()

    # 更新去重集合并持久化（首次/状态损坏时直接重建基线）
    for name, e in all_records:
        seen.add(f"{name}|{e['id']}")
    save_state(seen)

    if first_run:
        print(f"首次运行，仅建立基线（共记录 {len(all_records)} 场演出），不推送。")
    elif new_events:
        resp = ding_send_markdown(build_markdown(new_events))
        print(f"检测到 {len(new_events)} 场新演出，钉钉推送结果: {resp}")
    else:
        print("本次无新增演出，状态已更新。")

    if errors:
        print("部分页面抓取失败（本轮自动重试后仍失败，将在下轮补抓）:", "; ".join(errors))

    # 部分页面失败不致命（下轮运行会自动补抓），保持成功退出，避免工作流标红报错
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
