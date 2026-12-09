#!/usr/bin/env python3
"""
校园网课表 -> .ics
用法:
    pip install playwright
    playwright install chromium
    python schedule_to_ics.py

流程 (三步分开):
 1. login():            打开 CAS 登录页, 自动填账号密码(验证码可手动处理)
 2. open_schedule():    登录后不会自动跳转, 在门户页点击"课表"入口(可能新开标签页), 确认进入课表页
 3. fetch_all_weeks():  课表页默认是不精确的总表(weekNo 为空),
                        脚本依次打开"周次"下拉框选第1~20周, 监听对应 weekNo=N 的响应
 然后按节次时间表生成 .ics (标准库实现)
"""
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qsl

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ======================== 需要你修改的配置 ========================
# 账号密码和登录地址优先从环境变量读取 (GitHub Actions 里放在 Secrets 中), 本地运行也可直接改默认值
USERNAME = os.environ.get("CAS_USER", "你的学号")
PASSWORD = os.environ.get("CAS_PASS", "你的密码")
# CI=true 是 GitHub Actions 自动设置的; 本地想无界面运行可设 HEADLESS=1
HEADLESS = bool(os.environ.get("CI")) or os.environ.get("HEADLESS") == "1"

# 第1步: 登录入口 (CAS 登录页, 或学校门户首页, 会自动跳到 CAS)
LOGIN_URL = os.environ.get("LOGIN_URL", "https://这里填CAS登录页或校园网入口")
# CAS 登录页输入框选择器, 自动填写失败时用 F12 查看后改这里
USER_SELECTOR = 'input[name="username"], input#username, input[type="text"]'
PASS_SELECTOR = 'input[type="password"]'

# 第2步: 登录后停在门户页, 需要点击"课表"入口按钮 (点击后可能新开标签页, 脚本会自动切过去)
PORTAL_CLICK_XPATH = ("/html/body/div[1]/div[4]/div[2]/div/div/ul[2]/li/div/div/div/div[2]"
                      "/div/div[2]/div/div/ul/li/div[2]/a/p[2]")

# 第3步: 课表页上的"周次"下拉框 (Element UI 的 el-select), 按 label 文字"周次"定位
WEEK_SELECT_XPATH = "//label[normalize-space()='周次']/following-sibling::div//input"
# 下拉选项形如 "第1周(2026-09-06~2026-09-12)", 所以用"以 第N周( 开头"匹配; {n} 为周次
WEEK_OPTION_XPATH = "//li[contains(@class,'el-select-dropdown__item')][starts-with(normalize-space(.),'第{n}周(')]"

API_KEYWORD = "getTaskArrangedDetailByStudentSelf"   # XHR 地址里的关键字
WEEK_PARAM = "weekNo"                                # URL 中表示周次的参数名
FIRST_WEEK, LAST_WEEK = 1, 20

SEMESTER_START = date(2026, 9, 6)   # 第1周的第一天(周日)
OUTPUT_FILE = os.environ.get("OUTPUT_FILE", "schedule.ics")
CALENDAR_NAME = "课表"
ALARM_MINUTES = 15                  # 课前提醒分钟数, 设为 0 则不提醒
MERGE_ADJACENT = False              # True: 同一门课同教室连续的节次(如5,6 + 7,8)合并成一个事件
SAVE_RAW_JSON = not HEADLESS               # 把每周原始 JSON 存到 raw_json/ 方便排错
LOGIN_TIMEOUT = 60 if HEADLESS else 180   # 登录最长等待秒数(有界面时遇验证码可手动操作)
REFRESH_HOURS = 12                  # 建议日历软件的订阅刷新间隔(小时)
RESPONSE_TIMEOUT = 15000            # 选择周次后等待接口响应的毫秒数

# 使用"第3、4节较早时间表"的场所关键字 (十二号楼与体育场所)
SPECIAL_PLACE_KEYWORDS = ["12号楼", "十二号楼", "足球场", "操场", "球场", "体育", "田径", "运动"]
# ================================================================

# 节次时间表
NORMAL_TIMES = {
    1: ("08:25", "09:05"), 2: ("09:15", "09:55"),
    3: ("10:30", "11:10"), 4: ("11:15", "11:55"),
    5: ("13:00", "13:40"), 6: ("13:50", "14:30"),
    7: ("14:50", "15:30"), 8: ("15:40", "16:20"),
    9: ("16:30", "17:10"), 10: ("17:20", "18:00"),
}
SPECIAL_TIMES = dict(NORMAL_TIMES)
SPECIAL_TIMES[3] = ("10:10", "10:50")
SPECIAL_TIMES[4] = ("10:55", "11:35")

CN_TZ = timezone(timedelta(hours=8))


# ---------------------------- 抓取 ----------------------------
def xp(path: str) -> str:
    return "xpath=" + path


def diag(page) -> str:
    u = urlparse(page.url)
    try:
        title = page.title()
    except Exception:
        title = "?"
    return f"{u.scheme}://{u.netloc}{u.path} | 标题: {title}"


def login(page):
    """第1步: 登录 CAS"""
    page.goto(LOGIN_URL)
    try:
        page.wait_for_selector(PASS_SELECTOR, timeout=10000)
        page.locator(USER_SELECTOR).first.fill(USERNAME)
        pwd = page.locator(PASS_SELECTOR).first
        pwd.fill(PASSWORD)
        pwd.press("Enter")
        print("[*] 已自动填写账号密码并提交")
    except Exception as e:
        if HEADLESS:
            raise RuntimeError(f"找不到登录框({e.__class__.__name__}), 当前页面: {diag(page)}")
        print(f"[!] 自动填写未完成({e.__class__.__name__}), 请在浏览器里手动登录/过验证码")
    # 登录成功的标志: 密码框消失(页面已跳转)
    try:
        page.wait_for_selector(PASS_SELECTOR, state="detached", timeout=LOGIN_TIMEOUT * 1000)
    except Exception:
        if HEADLESS:
            raise RuntimeError(f"登录后仍停在登录页(密码错误/有验证码/IP被拦截?), 当前页面: {diag(page)}")
        print("[!] 等待登录超时, 仍继续尝试")
    page.wait_for_load_state("networkidle")
    print("[*] 登录完成")


def find_schedule_page(context, fallback):
    """在所有标签页里找出含"周次"下拉框的那一个"""
    for pg in reversed(context.pages):
        try:
            if pg.locator(xp(WEEK_SELECT_XPATH)).count() > 0:
                return pg
        except Exception:
            pass
    return fallback


def wait_schedule_ready(context, page):
    try:
        page.locator(xp(WEEK_SELECT_XPATH)).wait_for(state="visible", timeout=30000)
        return page
    except PWTimeout:
        if HEADLESS:
            raise RuntimeError(f"没有进入课表页, 当前页面: {diag(page)}")
        input("[!] 没确认进入课表页。请在浏览器里手动打开课表页面, 完成后回到这里按回车...")
        return find_schedule_page(context, page)


def open_schedule(context, page):
    """第2步: 登录后不会自动跳转, 在门户页点击课表入口, 确认进入课表页"""
    btn = page.locator(xp(PORTAL_CLICK_XPATH))
    try:
        btn.wait_for(state="visible", timeout=30000)
    except PWTimeout:
        if HEADLESS:
            raise RuntimeError(f"登录后没找到课表入口按钮, 当前页面: {diag(page)}")
        input("[!] 没找到课表入口按钮。请手动点进课表页面(新开标签页也可以), 完成后按回车...")
        return wait_schedule_ready(context, find_schedule_page(context, page))
    try:
        with context.expect_page(timeout=8000) as info:   # 入口通常会新开标签页
            btn.click()
        target = info.value
        target.wait_for_load_state("domcontentloaded")
    except PWTimeout:
        target = page                                      # 没新开标签页, 就在原页面
    target = wait_schedule_ready(context, target)
    print("[*] 已进入课表页面")
    return target


def is_week_response(resp, week: int) -> bool:
    if API_KEYWORD not in resp.url:
        return False
    q = dict(parse_qsl(urlparse(resp.url).query, keep_blank_values=True))
    return q.get(WEEK_PARAM) == str(week)


def select_week(page, week: int):
    """点开"周次"下拉框并选择第 week 周"""
    page.locator(xp(WEEK_SELECT_XPATH)).click()
    page.wait_for_timeout(300)  # 等下拉面板展开
    page.locator(xp(WEEK_OPTION_XPATH.format(n=week))).click()


def fetch_all_weeks(page):
    """第3步: 逐周选择, 监听带 weekNo=N 的接口响应"""
    weeks, missing = {}, []
    for w in range(FIRST_WEEK, LAST_WEEK + 1):
        try:
            with page.expect_response(lambda r, w=w: is_week_response(r, w),
                                      timeout=RESPONSE_TIMEOUT) as info:
                select_week(page, w)
            data = info.value.json()
        except Exception as e:
            print(f"[!] 第{w}周失败: {e.__class__.__name__}: {str(e).splitlines()[0]}")
            missing.append(w)
            page.keyboard.press("Escape")  # 收起可能还开着的下拉框
            continue
        if data.get("code") != 0:
            print(f"[!] 第{w}周接口返回异常: {data.get('message')}")
            missing.append(w)
            continue
        weeks[w] = data
        print(f"[+] 第{w}周 OK")
        if SAVE_RAW_JSON:
            Path("raw_json").mkdir(exist_ok=True)
            Path(f"raw_json/week_{w:02d}.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if missing:
        print(f"[!] 未获取到的周次: {missing}")
    return weeks


def run_crawler():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)  # 本地有界面运行时, 遇验证码可手动处理
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
            locale="zh-CN", timezone_id="Asia/Shanghai",
            viewport={"width": 1440, "height": 900})
        page = context.new_page()
        login(page)
        schedule_page = open_schedule(context, page)
        weeks = fetch_all_weeks(schedule_page)
        browser.close()
    return weeks


# ---------------------------- 解析 ----------------------------
def is_special_place(room: str) -> bool:
    return any(k in (room or "") for k in SPECIAL_PLACE_KEYWORDS)


def parse_events(weeks: dict):
    """
    每周接口返回的 taskArrangedDetailDTOList 都是"该周"有的课
    (其中 weekNo 字段是该课程时段的全部上课周, 这里不需要用它)。
    dayOfWeek: 1=周一 ... 5=周五, 6=周六, 7(或0)=周日; 每周从周日开始。
    """
    events = []
    for w, data in sorted(weeks.items()):
        week_start = SEMESTER_START + timedelta(days=7 * (w - 1))  # 该周周日
        for stu in data.get("data") or []:
            for it in stu.get("taskArrangedDetailDTOList") or []:
                secs = sorted(int(x) for x in str(it["classHour"]).split(",") if x.strip())
                if not secs:
                    continue
                day = week_start + timedelta(days=int(it["dayOfWeek"]) % 7)
                room = it.get("classroomName") or ""
                table = SPECIAL_TIMES if is_special_place(room) else NORMAL_TIMES
                events.append({
                    "task_id": it.get("teachingTaskId", ""),
                    "name": it.get("courseName", "未命名课程"),
                    "room": room,
                    "teacher": it.get("teacherName", ""),
                    "class": it.get("className", ""),
                    "week": w,
                    "date": day,
                    "first": secs[0],
                    "last": secs[-1],
                    "start": table[secs[0]][0],
                    "end": table[secs[-1]][1],
                    "table": table,
                })
    # 去重
    uniq = {}
    for e in events:
        uniq[(e["task_id"], e["date"], e["first"], e["last"])] = e
    events = sorted(uniq.values(), key=lambda e: (e["date"], e["first"]))

    if MERGE_ADJACENT:
        merged = []
        for e in events:
            if merged:
                m = merged[-1]
                if (m["task_id"] == e["task_id"] and m["room"] == e["room"]
                        and m["date"] == e["date"] and m["last"] + 1 == e["first"]):
                    m["last"] = e["last"]
                    m["end"] = e["table"][e["last"]][1]
                    continue
            merged.append(dict(e))
        events = merged
    return events


# ---------------------------- ICS ----------------------------
def esc(s: str) -> str:
    return (str(s).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n"))


def fold(line: str) -> str:
    """RFC5545: 每行不超过75字节, 续行以空格开头(按UTF-8字符边界切)"""
    out, cur, cur_len = [], "", 0
    limit = 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if cur_len + n > limit:
            out.append(cur)
            cur, cur_len, limit = " " + ch, 1 + n, 75
        else:
            cur += ch
            cur_len += n
    out.append(cur)
    return "\r\n".join(out)


def to_utc(d: date, hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    dt = datetime(d.year, d.month, d.day, h, m, tzinfo=CN_TZ)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_ics(events) -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//campus-schedule//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{esc(CALENDAR_NAME)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
        f"REFRESH-INTERVAL;VALUE=DURATION:PT{REFRESH_HOURS}H",
        f"X-PUBLISHED-TTL:PT{REFRESH_HOURS}H",
    ]
    for e in events:
        sec = f"第{e['first']}节" if e["first"] == e["last"] else f"第{e['first']}-{e['last']}节"
        desc = f"教师: {e['teacher']}\n节次: {sec}\n周次: 第{e['week']}周\n班级: {e['class']}"
        uid = f"{e['task_id']}-{e['date']:%Y%m%d}-{e['first']}-{e['last']}@campus-schedule"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{now}",
            f"DTSTART:{to_utc(e['date'], e['start'])}",
            f"DTEND:{to_utc(e['date'], e['end'])}",
            f"SUMMARY:{esc(e['name'])}",
            f"LOCATION:{esc(e['room'])}",
            f"DESCRIPTION:{esc(desc)}",
        ]
        if ALARM_MINUTES > 0:
            lines += [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{esc(e['name'])}",
                f"TRIGGER:-PT{ALARM_MINUTES}M",
                "END:VALARM",
            ]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


def main():
    weeks = run_crawler()
    expected = LAST_WEEK - FIRST_WEEK + 1
    if len(weeks) != expected:
        # 数据不全就不输出, 否则订阅里缺的周次会被当作"课被取消"
        raise SystemExit(f"只拿到 {len(weeks)}/{expected} 周数据, 放弃生成, 保留上一次的日历")
    events = parse_events(weeks)
    if not events:
        raise SystemExit("解析出 0 个课程事件, 放弃生成")
    Path(OUTPUT_FILE).write_text(build_ics(events), encoding="utf-8", newline="")
    print(f"[✓] 共 {len(events)} 个课程事件, 已写入 {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
