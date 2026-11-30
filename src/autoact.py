#!/usr/bin/env python3
"""autoact.py — 服务器端定时跑（仅 Python 标准库）

配置（默认同目录 config.json）:
  {
    "phone": "13800000000",
    "password": "your-password",
    "times": ["07:30"]
  }

登录优先级:
  1. session.json 里的会话仍有效 → 直接复用
  2. 配置里有 phone + password → 自动密码登录，并写回 session.json
  3. 都没有 → 先运行 python autoact.py login --sms 做一次交互式短信登录

其余配置缺省即用 DEFAULTS；times 也可写成 at，支持一天多个时刻或 runs+window 均分。

常用:
  python autoact.py login --sms       # 交互式短信登录（只需一次）
  python autoact.py daemon            # 前台常驻，按配置时刻触发
  python autoact.py run               # 立即跑一次（cron / systemd timer 可调用）
  python autoact.py status
  python autoact.py schedule --at 07:30,19:00
  python autoact.py cancel

密码只从 config.json（或 HP_TRACK_PHONE / HP_TRACK_PASSWORD）读取，不写日志；
建议 chmod 600 config.json。
"""
import argparse
import datetime
import getpass
import json
import math
import os
import random
import re
import signal
import stat
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import school as core  # noqa: E402

DEFAULT_CONFIG = os.path.join(HERE, "config.json")
CONFIG_FILE = os.environ.get("HP_TRACK_CONFIG") or DEFAULT_CONFIG
LOG_FILE = os.path.join(core.data_dir(), "autoact.log")
RUN_LOG_DIR = os.path.join(core.data_dir(), "logs")
RUN_LOG_KEEP = 200
LOG_MAX_BYTES = 1024 * 1024
POLL_SECONDS = 10
GRACE_SECONDS = 60
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_CN = ("一", "二", "三", "四", "五", "六", "日")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
WINDOW_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")

DEFAULTS = {
    "enabled": True,
    "phone": "",
    "password": "",
    "times": ["06:30"],     # 触发时刻；也可在配置里写 at
    "runs": 0,              # >0：每天跑几次，按 window 均分（覆盖 times）
    "window": "06:30-21:30",  # runs>0 时的均分窗口
    "days": [],             # 空 = 每天
    "mileage": 2000,
    "wait": 0,              # 0 = 按服务端配速自动
    "jitter": 0,
    "resume": True,
    "accept_invalid": False,
    "strict_area": False,
    "no_area": False,
    "max_attempts": 2,
    "retry_delay": 300,
    "web_host": "127.0.0.1",  # 网页监听地址；0.0.0.0 = 局域网可访问
    "web_port": 8737,       # 网页管理端口（school_web.py 读取）
}

STOP = threading.Event()


class AuthProblem(Exception):
    """会话缺失/过期/账号密码错误：重试不会自己好。"""


class NetworkProblem(Exception):
    """网络或服务端暂时不可用：可以重试。"""


# ---------------- 日志 ----------------
class Logger:
    """同时写控制台与日志文件；所有内容先过 core.redact。"""

    def __init__(self, path: str = LOG_FILE, echo: bool = True):
        self.path = path
        self.echo = echo

    def __call__(self, msg):
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {core.redact(str(msg))}"
        if self.echo:
            try:
                print(line, flush=True)
            except (OSError, ValueError):
                pass
        if not self.path:
            return
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > LOG_MAX_BYTES:
                os.replace(self.path, self.path + ".1")
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def _logger(a) -> Logger:
    path = a.log_file if a.log_file is not None else ("" if a.no_log else LOG_FILE)
    return Logger(path=path, echo=not a.quiet)


class TeeLogger:
    """同一条日志同时写进多个 Logger（主日志 + 本次运行日志）。"""

    def __init__(self, *loggers):
        self.loggers = loggers

    def __call__(self, msg):
        for logger in self.loggers:
            logger(msg)


def _prune_run_logs(keep: int = RUN_LOG_KEEP):
    try:
        paths = [os.path.join(RUN_LOG_DIR, name)
                 for name in os.listdir(RUN_LOG_DIR) if name.endswith(".log")]
    except OSError:
        return
    if len(paths) <= keep:
        return

    def mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    paths.sort(key=mtime, reverse=True)
    for path in paths[keep:]:
        try:
            os.remove(path)
        except OSError:
            pass


def _run_logger(base, tag: str, enabled: bool = True):
    """为一次执行新建独立日志文件（同时写主日志）；返回 (logger, path)。"""
    if not enabled:
        return base, ""
    try:
        os.makedirs(RUN_LOG_DIR, exist_ok=True)
        # 用点分隔：避免红色脱敏规则把长文件名当成 token
        name = f"{datetime.datetime.now():%Y%m%d-%H%M%S}.{tag}.{os.getpid()}.log"
        path = os.path.join(RUN_LOG_DIR, name)
        with open(path, "a", encoding="utf-8"):      # 先把文件落下来，保证每次执行都有
            pass
    except OSError as e:
        base(f"无法创建运行日志：{e}")
        return base, ""
    base(f"本次运行日志：{path}")
    _prune_run_logs()
    return TeeLogger(base, Logger(path=path, echo=False)), path


def _log_run_header(log, cfg, trigger: str = ""):
    phone, password = credentials(cfg)
    log(f"执行开始 {datetime.datetime.now():%Y-%m-%d %H:%M:%S} pid={os.getpid()}"
        + (f" 触发={trigger}" if trigger else ""))
    log(f"计划：{describe_plan(cfg)}")
    log(f"账号：{core.mask_phone(phone) if phone else '未配置'}"
        f"  密码：{'已配置' if password else '未配置'}")


def _log_run_footer(log, outcome: str, detail: str = ""):
    state = core.load_run_state()
    log(f"执行结束 outcome={outcome}" + (f"  detail={detail}" if detail else ""))
    if state:
        log(f"本地记录：status={state.get('status')} record_id={state.get('record_id')} "
            f"剩余={core.run_remaining_ms(state) // 1000}s")


def _force_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


# ---------------- 计划解析 ----------------
def parse_times(values) -> list:
    """HH:MM 列表；允许 "07:30,19:00" 与多次 --at，去重后排序。"""
    if isinstance(values, str):
        values = [values]
    out = set()
    for raw in values or []:
        for part in str(raw).replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            m = TIME_RE.match(part)
            if not m:
                raise ValueError(f"时刻格式应为 HH:MM（24 小时制）：{part}")
            out.add(f"{int(m.group(1)):02d}:{m.group(2)}")
    if not out:
        raise ValueError("至少需要一个触发时刻（times 或 at）")
    return sorted(out)


def _day_index(token: str) -> int:
    t = token.strip().lower()
    if t in WEEKDAY_NAMES:
        return WEEKDAY_NAMES.index(t)
    if t.isdigit() and 1 <= int(t) <= 7:
        return int(t) - 1
    raise ValueError(f"无法识别的星期：{token}（用 mon-sun 或 1-7）")


def parse_days(values) -> list:
    """返回 0=周一 … 6=周日；空列表表示每天。支持 mon-fri / 1-5 / 逗号分隔。"""
    if isinstance(values, str):
        values = [values]
    out = set()
    for raw in values or []:
        for part in str(raw).replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if part.lower() in ("all", "daily", "每天"):
                out.update(range(7))
                continue
            if "-" in part:
                lo, _, hi = part.partition("-")
                a, b = _day_index(lo), _day_index(hi)
                if a > b:
                    raise ValueError(f"星期区间应从小到大：{part}")
                out.update(range(a, b + 1))
            else:
                out.add(_day_index(part))
    return sorted(out)


def _days_from_config(values) -> list:
    """配置文件里的 days 允许星期名或 0–6 下标（0=周一），统一成下标。"""
    if isinstance(values, str):
        values = [values]
    out = set()
    for item in values or []:
        if isinstance(item, int) and not isinstance(item, bool):
            if not 0 <= item <= 6:
                raise ValueError(f"星期下标应在 0–6：{item}")
            out.add(item)
        else:
            out.update(parse_days([str(item)]))
    return sorted(out)


def expand_runs(runs: int, window: str) -> list:
    """把「每天 N 次 + 窗口」均分成具体时刻（含两端）。"""
    try:
        runs = int(runs)
    except (TypeError, ValueError):
        raise ValueError(f"runs 必须是整数：{runs}") from None
    if runs < 1:
        raise ValueError("runs 至少为 1")
    m = WINDOW_RE.match(str(window or "").strip())
    if not m:
        raise ValueError(f"window 格式应为 HH:MM-HH:MM：{window or '（空）'}")
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = int(m.group(3)) * 60 + int(m.group(4))
    if end <= start:
        raise ValueError(f"窗口结束时刻必须晚于开始时刻（只支持同一天）：{window}")
    if runs > end - start + 1:
        raise ValueError(f"窗口只有 {end - start + 1} 分钟，放不下 {runs} 次")
    if runs == 1:
        return [f"{start // 60:02d}:{start % 60:02d}"]
    step = (end - start) / (runs - 1)
    slots = sorted({int(round(start + i * step)) for i in range(runs)})
    if len(slots) != runs:
        raise ValueError("窗口太窄，均分后出现重复时刻；加大窗口或减少次数")
    return [f"{s // 60:02d}:{s % 60:02d}" for s in slots]


def next_trigger(times, days=None, now=None, grace: int = 0, after=None):
    """下一次应触发的本地时刻；没有可用时刻时返回 None。"""
    now = now or datetime.datetime.now()
    floor = now - datetime.timedelta(seconds=max(0, grace))
    if after is not None and after >= floor:
        floor = after + datetime.timedelta(seconds=1)
    for offset in range(0, 8):
        day = now.date() + datetime.timedelta(days=offset)
        if days and day.weekday() not in days:
            continue
        for hhmm in sorted(times):
            hh, mm = (int(x) for x in hhmm.split(":"))
            at = datetime.datetime.combine(day, datetime.time(hh, mm))
            if at >= floor:
                return at
    return None


def normalize_config(raw) -> dict:
    """缺项补 DEFAULTS，越界值夹到安全范围；不合法直接 ValueError。"""
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    cfg["phone"] = str(cfg.get("phone") or "").strip()
    cfg["password"] = str(cfg.get("password") or "")       # 密码不 strip，空格也算字符
    cfg["days"] = _days_from_config(cfg.get("days"))
    try:
        cfg["mileage"] = max(2000, int(cfg.get("mileage") or 2000))
        cfg["wait"] = max(0, int(cfg.get("wait") or 0))
        cfg["jitter"] = max(0, int(cfg.get("jitter") or 0))
        cfg["max_attempts"] = max(1, int(cfg.get("max_attempts") or 1))
        cfg["retry_delay"] = max(0, int(cfg.get("retry_delay") or 0))
        cfg["runs"] = max(0, int(cfg.get("runs") or 0))
    except (TypeError, ValueError):
        raise ValueError("mileage / wait / jitter / max_attempts / retry_delay / runs 必须是整数") from None
    cfg["window"] = str(cfg.get("window") or "").strip()
    at = raw.get("at") if isinstance(raw, dict) else None
    if cfg["runs"] > 0:
        cfg["times"] = expand_runs(cfg["runs"], cfg["window"])
    elif at is not None:
        cfg["times"] = parse_times(at)
    else:
        times = cfg.get("times")
        if isinstance(times, str):
            times = [times]
        cfg["times"] = parse_times(times)
    try:
        web_port = int(cfg.get("web_port") or 8737)
    except (TypeError, ValueError):
        web_port = 8737
    cfg["web_port"] = web_port if 1 <= web_port <= 65535 else 8737
    cfg["web_host"] = str(cfg.get("web_host") or "127.0.0.1").strip() or "127.0.0.1"
    if cfg["wait"]:
        cfg["wait"] = max(360, cfg["wait"])
    for key in ("enabled", "resume", "accept_invalid", "strict_area", "no_area"):
        cfg[key] = bool(cfg.get(key))
    if cfg["strict_area"] and cfg["no_area"]:
        raise ValueError("strict_area 与 no_area 不能同时为真")
    return cfg


def describe_plan(cfg) -> str:
    if not cfg["days"] or len(cfg["days"]) == 7:
        days = "每天"
    else:
        days = "、".join(f"周{WEEKDAY_CN[d]}" for d in cfg["days"])
    if cfg.get("runs", 0) > 0:
        when = f"{cfg['runs']} 次/日 " + "/".join(cfg["times"])
    else:
        when = "时刻 " + "/".join(cfg["times"])
    bits = [when, days, f"{cfg['mileage']}m"]
    bits.append(f"{cfg['wait']}s" if cfg["wait"] else "时长自动")
    if cfg["jitter"]:
        bits.append(f"抖动≤{cfg['jitter']}s")
    if not cfg["resume"]:
        bits.append("不自动续跑")
    if cfg["accept_invalid"]:
        bits.append("允许不合格")
    if cfg["strict_area"]:
        bits.append("严格校区")
    if cfg["no_area"]:
        bits.append("不查校区")
    if not cfg["enabled"]:
        bits.append("已停用")
    return " · ".join(bits)


def load_config(strict: bool = True):
    """读配置；strict=False 时文件不存在返回 None，内容坏了仍然报错。"""
    if not os.path.exists(CONFIG_FILE):
        if strict:
            raise FileNotFoundError(CONFIG_FILE)
        return None
    try:
        # utf-8-sig：Windows 记事本等工具会给 UTF-8 文件加 BOM，直接按 utf-8 读会报错
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"配置文件读取失败：{e}") from e
    return normalize_config(raw)


def effective_config() -> dict:
    """实际生效配置：config.json 优先；没有文件时用 DEFAULTS。"""
    cfg = load_config(strict=False)
    return cfg if cfg is not None else normalize_config({})


def save_config(cfg: dict):
    """原子写；POSIX 下把权限收成 600（文件里有密码）。"""
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONFIG_FILE)


def set_config_path(path: str):
    global CONFIG_FILE
    CONFIG_FILE = os.path.abspath(path) if path else (os.environ.get("HP_TRACK_CONFIG") or DEFAULT_CONFIG)


def config_permission_warning() -> str:
    if os.name != "posix" or not os.path.exists(CONFIG_FILE):
        return ""
    try:
        mode = stat.S_IMODE(os.stat(CONFIG_FILE).st_mode)
    except OSError:
        return ""
    if mode & 0o077:
        return f"安全提示：{CONFIG_FILE} 权限为 {mode:o}，建议 chmod 600（文件里有密码）"
    return ""


def credentials(cfg) -> tuple:
    """手机号/密码：环境变量优先，其次配置文件。"""
    phone = os.environ.get("HP_TRACK_PHONE") or (cfg or {}).get("phone") or ""
    password = os.environ.get("HP_TRACK_PASSWORD") or (cfg or {}).get("password") or ""
    return str(phone).strip(), str(password)


def _merge_overrides(cfg, a) -> dict:
    merged = dict(cfg)
    for key in ("mileage", "wait", "jitter", "max_attempts", "retry_delay"):
        val = getattr(a, key, None)
        if val is not None:
            merged[key] = val
    for key in ("accept_invalid", "strict_area", "no_area"):
        val = getattr(a, key, None)
        if val is not None:
            merged[key] = bool(val)
    return normalize_config(merged)


# ---------------- 登录 ----------------
def _code_ok(r) -> bool:
    return isinstance(r, dict) and r.get("code") == 1


def _networkish(r) -> bool:
    return isinstance(r, dict) and (r.get("code") in (-98, -99) or bool(r.get("error_code")))


def _error_text(r) -> str:
    msg = (r or {}).get("message") if isinstance(r, dict) else r
    return core.redact(str(msg or "未知错误"))[:200]


def _drop_session():
    try:
        os.remove(core.SESSION_FILE)
    except FileNotFoundError:
        pass


def ensure_client(cfg, log):
    """返回可用的 (client, profile)；认证失败抛 AuthProblem，网络失败抛 NetworkProblem。"""
    session = core.load_session()
    if session.get("sid"):
        client = core.School(session.get("sid"), session.get("uid"))
        try:
            info = client.userinfo()
        except Exception as e:  # noqa: BLE001
            code, hint = core.classify_error(e)
            raise NetworkProblem(f"会话检查失败 [{code}]：{hint}") from e
        if core.is_expired(info):
            log("缓存会话已过期，改用配置里的手机号/密码登录")
            _drop_session()
        elif _code_ok(info):
            return client, info.get("data") or {}
        elif _networkish(info):
            raise NetworkProblem(f"会话检查失败：{_error_text(info)}")
        else:
            log(f"缓存会话不可用：{_error_text(info)}")
            _drop_session()

    phone, password = credentials(cfg)
    if not phone or not password:
        raise AuthProblem("没有可用会话，且未配置 phone/password；请填写 config.json，"
                          "或先运行 python autoact.py login --sms")
    if not PHONE_RE.match(phone):
        raise AuthProblem(f"配置的手机号格式不对：{core.mask_phone(phone)}")

    client = core.School()
    try:
        r = client.login_password(phone, password)
    except Exception as e:  # noqa: BLE001
        code, hint = core.classify_error(e)
        raise NetworkProblem(f"密码登录失败 [{code}]：{hint}") from e
    if _networkish(r):
        raise NetworkProblem(f"密码登录失败：{_error_text(r)}")
    if not _code_ok(r) or not client.sid:
        raise AuthProblem(f"密码登录失败：{_error_text(r)}")

    info = r.get("data") or {}
    try:                                  # 拿完整账号字段（配速/步频区间在 userinfo 里）
        check = client.userinfo()
        if _code_ok(check) and check.get("data"):
            info = check["data"]
    except Exception:  # noqa: BLE001
        pass
    log(f"密码登录成功：{core.mask_phone(phone)}")
    return client, info


def _call(fn, *args):
    """调用业务接口；会话失效/网络错误统一转成异常。"""
    try:
        r = fn(*args)
    except Exception as e:  # noqa: BLE001
        code, hint = core.classify_error(e)
        raise NetworkProblem(f"请求失败 [{code}]：{hint}") from e
    if core.is_expired(r):
        raise AuthProblem("登录已过期（code=-2）")
    if _networkish(r):
        raise NetworkProblem(f"请求失败：{_error_text(r)}")
    return r


# ---------------- 跑步 ----------------
def resolve_metrics(cfg, profile):
    mileage = max(2000, int(cfg["mileage"]))
    wait = int(cfg["wait"] or 0)
    if wait <= 0:
        wait = core.plan_wait(profile, mileage)
    wait = max(360, wait)
    steps, pace, notes = core.plan_metrics(profile, mileage, wait)
    if notes:
        raise ValueError("参数不合规：" + "；".join(notes)
                         + f"（建议 wait≈{core.plan_wait(profile, mileage)}s）")
    return mileage, wait, steps, pace


def _wait_remaining(state, log):
    """按真实流逝时间等待；收到停止信号则中断（记录保持可续状态）。"""
    last = None
    while True:
        left = core.run_remaining_ms(state)
        if left <= 0:
            return
        sec = math.ceil(left / 1000)
        if last is None or last - sec >= 60 or sec <= 5:
            log(f"剩余 {sec}s")
            last = sec
        if not _nap(min(5.0, left / 1000.0)):
            raise KeyboardInterrupt


def _poster(client):
    """给 core.submit_record 用的 post：会话失效/网络错误在这里拦成异常。"""
    def post(path, body):
        r = client.post(path, body)
        if core.is_expired(r):
            raise AuthProblem("登录已过期（code=-2）")
        if _networkish(r):
            raise NetworkProblem(f"请求失败：{_error_text(r)}")
        return r
    return post


def _submit(client, profile, cfg, state, log, outcome):
    """提交已创建的记录（首次与续跑共用）。"""
    try:
        core.submit_record(_poster(client), state, profile,
                           accept_invalid=bool(cfg.get("accept_invalid")), log=log)
    except (AuthProblem, NetworkProblem) as e:
        core.mark_failure(state, e)
        raise
    except ValueError as e:
        log(f"提交中止：{e}")
        return "failed", str(e)
    except Exception as e:  # noqa: BLE001
        core.mark_failure(state, e)
        raise

    rid = state.get("record_id")
    try:
        detail = _call(client.record_info, rid).get("data", {})
    except (AuthProblem, NetworkProblem) as e:
        log(f"记录已提交，但读取详情失败：{e}")
        return outcome, ""
    log(f"完成 record_id={detail.get('id') or rid} 里程={detail.get('mileage')} "
        f"时长={detail.get('running_time')}s 配速={detail.get('pace')} "
        f"状态={detail.get('status')} {detail.get('warning') or ''}".rstrip())
    return outcome, ""


def _start(client, profile, cfg, log):
    try:
        mileage, wait, steps, pace = resolve_metrics(cfg, profile)
    except ValueError as e:
        return "invalid", str(e)
    payload = _call(client.random_points, core.QUERY_LAT, core.QUERY_LNG)
    try:
        points, origin = core.parse_randrun(payload)
    except ValueError as e:
        return "failed", str(e)
    log("点位 " + " / ".join(p["point_name"] for p in points))

    if not cfg.get("no_area"):
        inside, total, outside = core.check_area(points, origin)
        if inside < total:
            msg = f"{total - inside}/{total} 个点位不在已知校区边界内（{'、'.join(outside)}）"
            if cfg.get("strict_area"):
                return "invalid", msg + "；已知边界只覆盖校区，换校区请关掉边界检查"
            log(f"提示：{msg}")
        else:
            log(f"点位校验 {inside}/{total} 在校区边界内")

    log(f"新建记录：{mileage}m / {wait}s / {steps} 步 / 配速 {pace} min/km")
    t0 = datetime.datetime.now()
    state = {"slot": core.slot_of(t0), "mileage": mileage, "distance": mileage,
             "wait": wait, "duration_ms": wait * 1000, "start_ms": int(t0.timestamp() * 1000),
             "steps": steps, "pace": pace,
             "start_time": t0.isoformat(timespec="seconds"),
             "points": [p["point_name"] for p in points],
             "geo": {"origin": origin, "points": points},
             "student_id": profile.get("id"),
             "track_seed": random.randrange(1 << 30),
             "submission_end_ms": None,
             "record_id": None, "status": "create_pending"}
    core.save_run_state(state)

    try:
        rid = _call(client.create_line, points)
    except AuthProblem:
        state.update(status="create_unknown", error="会话失效，创建结果未知")
        core.save_run_state(state)
        raise
    except NetworkProblem as e:
        state.update(status="create_unknown", error=str(e))
        core.save_run_state(state)
        return "failed", str(e)
    if not rid:
        state.update(status="create_unknown", error="createLine 未返回 record_id")
        core.save_run_state(state)
        return "failed", "createLine 未返回 record_id，已标记 create_unknown；先到小程序核实"

    state.update(status="created", record_id=rid)
    core.save_run_state(state)
    log(f"record_id={rid}，等待 {wait}s")
    _wait_remaining(state, log)
    return _submit(client, profile, cfg, state, log, "ok")


def _resume(client, profile, cfg, log):
    state = core.load_run_state()
    if not state:
        return "failed", "没有本地记录状态"
    if state.get("status") in core.RUN_TERMINAL:
        return "failed", f"记录已是终态（{state.get('status')}）"
    if not core.run_resumable(state):
        return "skipped", f"状态 {state.get('status')} 不可续跑"
    if str(profile.get("id")) != str(state.get("student_id")):
        return "invalid", "当前登录账号与本地记录不一致，不能用它续跑"

    log(f"续跑 record_id={state.get('record_id')} status={state.get('status')} "
        f"已跑 {core.run_moving_ms(state) // 1000}s")
    _wait_remaining(state, log)
    return _submit(client, profile, cfg, state, log, "resumed")


def execute_once(cfg, log) -> tuple:
    """执行一次完整流程；返回 (outcome, detail)。

    outcome: ok / resumed / skipped / invalid / failed
    """
    try:
        client, profile = ensure_client(cfg, log)
        log(f"账号 {core.mask_phone(profile.get('iphone'))} 已就绪")

        prev = core.load_run_state()
        if core.run_unresolved(prev):
            if core.run_rejected(prev):
                log(f"上次记录被服务端判为不合格 record_id={prev.get('record_id')}；"
                    "续跑只会重复失败，本次跳过。确认无需处理请运行 school.py abandon 后重跑")
                return "skipped", f"不合格 record_id={prev.get('record_id')}"
            if core.run_resumable(prev) and cfg.get("resume", True):
                log(f"发现可续记录 record_id={prev.get('record_id')} status={prev.get('status')}，"
                    f"本次改为续跑（还差 {core.run_remaining_ms(prev) // 1000}s）")
                return _resume(client, profile, cfg, log)
            log(f"上次记录未收尾 status={prev.get('status')} record_id={prev.get('record_id')}；"
                "本次跳过。确认无需处理后运行 school.py abandon")
            return "skipped", f"未收尾 {prev.get('status')}"
        return _start(client, profile, cfg, log)
    except AuthProblem as e:
        return "invalid", str(e)
    except NetworkProblem as e:
        return "failed", str(e)
    except KeyboardInterrupt:
        raise
    except Exception as e:  # noqa: BLE001
        state = core.load_run_state()
        if state:
            core.mark_failure(state, e)
        return "failed", core.redact(str(e))


def run_with_retries(cfg, log) -> tuple:
    attempts = max(1, int(cfg.get("max_attempts") or 1))
    delay = max(0, int(cfg.get("retry_delay") or 0))
    outcome, detail = "failed", "未执行"
    for i in range(1, attempts + 1):
        log(f"开始执行（第 {i}/{attempts} 次）")
        try:
            outcome, detail = execute_once(cfg, log)
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            outcome, detail = "failed", core.redact(str(e))
            log(f"执行异常：{detail}")
        if outcome in ("ok", "resumed", "skipped", "invalid"):
            return outcome, detail
        state = core.load_run_state()
        if core.run_unresolved(state):
            if core.run_rejected(state):
                log(f"本地记录已被服务端判为不合格（record_id={state.get('record_id')}），"
                    "不会自动重试；school.py abandon 后重跑，或 resume --accept-invalid 强交")
            elif core.run_resumable(state):
                log(f"本地记录可续跑（status={state.get('status')} record_id={state.get('record_id')}），"
                    "本次不立即重试；下次触发会自动续跑，也可手动 school.py resume")
            else:
                log(f"本地状态 {state.get('status')}（record_id={state.get('record_id')}）"
                    "属于结果不确定，停止自动重试；请到小程序核实")
            return "unresolved", detail
        if i < attempts:
            log(f"{delay}s 后重试（本次失败没有留下未收尾记录）")
            if not _nap(delay):
                break
    return outcome, detail


def _nap(seconds: float) -> bool:
    """可被停止事件打断的等待；返回 False 表示收到停止信号。"""
    end = time.time() + max(0.0, seconds)
    while not STOP.is_set():
        left = end - time.time()
        if left <= 0:
            return True
        STOP.wait(min(left, 1.0))
    return False


# ---------------- 子命令 ----------------
def _load_for_command():
    try:
        cfg = effective_config()
        return cfg, None
    except ValueError as e:
        return None, str(e)


def cmd_login(a) -> int:
    cfg, err = _load_for_command()
    if err:
        print(f"配置无效，按空配置处理：{err}", file=sys.stderr)
        cfg = normalize_config({})
    phone = (a.phone or credentials(cfg)[0] or "").strip()
    if not phone:
        try:
            phone = input("手机号: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消", file=sys.stderr)
            return 2
    if not PHONE_RE.match(phone):
        print("手机号格式不对（11 位）", file=sys.stderr)
        return 2

    client = core.School()
    if a.sms:
        r = client.send_sms(phone)
        if not _code_ok(r):
            print(f"发送验证码失败：{_error_text(r)}", file=sys.stderr)
            return 1
        try:
            code = input("短信验证码: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消", file=sys.stderr)
            return 2
        if not code:
            print("没有输入验证码", file=sys.stderr)
            return 2
        r = client.login_sms(phone, code)
    else:
        password = credentials(cfg)[1]
        if not password:
            try:
                password = getpass.getpass("密码: ")
            except (EOFError, KeyboardInterrupt):
                print("\n已取消", file=sys.stderr)
                return 2
        r = client.login_password(phone, password)

    if not _code_ok(r) or not client.sid:
        print(f"登录失败：{_error_text(r)}", file=sys.stderr)
        return 1
    print(f"登录成功：{core.mask_phone(phone)}（会话已保存到 {core.SESSION_FILE}）")
    if not a.sms and not credentials(cfg)[1]:
        print("提示：把 phone/password 写进 config.json，daemon 才能在会话过期后自动重登")
    return 0


def cmd_schedule(a) -> int:
    try:
        existing = load_config(strict=False)
    except ValueError as e:
        print(f"原配置无效，将覆盖：{e}")
        existing = None
    base = dict(existing or DEFAULTS)

    if a.at and a.runs is not None:
        print("--at 与 --runs 不能同时使用（时刻列表 vs 按次均分，二选一）", file=sys.stderr)
        return 2
    if a.at:
        try:
            base["times"] = parse_times(a.at)
        except ValueError as e:
            print(f"参数无效：{e}", file=sys.stderr)
            return 2
        base["runs"] = 0
    elif a.runs is not None:
        base["runs"] = a.runs
        if a.window is not None:
            base["window"] = a.window
    elif a.window is not None:
        if not base.get("runs"):
            print("--window 需要配合 --runs 使用", file=sys.stderr)
            return 2
        base["window"] = a.window
    elif not existing:
        print("第一次设置需要给时刻或次数：--at 07:30,19:00 或 --runs 3 --window 07:00-19:00",
              file=sys.stderr)
        return 2
    if a.days is not None:
        try:
            base["days"] = parse_days(a.days)
        except ValueError as e:
            print(f"参数无效：{e}", file=sys.stderr)
            return 2
    if a.disable is not None:
        base["enabled"] = not a.disable

    try:
        cfg = _merge_overrides(base, a)
    except ValueError as e:
        print(f"参数无效：{e}", file=sys.stderr)
        return 2
    save_config(cfg)

    print(f"已保存配置：{CONFIG_FILE}")
    print(f"  {describe_plan(cfg)}")
    nxt = next_trigger(cfg["times"], cfg["days"]) if cfg["enabled"] else None
    print(f"  下一次触发：{nxt:%Y-%m-%d %H:%M}" if nxt else "  下一次触发：无（计划已停用）")
    if not credentials(cfg)[0] or not credentials(cfg)[1]:
        print("  提示：手机号/密码还不完整；可填 config.json，或先 login --sms")
    warn = config_permission_warning()
    if warn:
        print("  " + warn)
    print("  前台常驻：python autoact.py daemon")
    print("  一次执行：python autoact.py run（系统 cron / systemd timer 可调用）")
    return 0


def cmd_daemon(a) -> int:
    log = _logger(a)
    cfg, err = _load_for_command()
    if err:
        print(f"配置无效：{err}", file=sys.stderr)
        return 2
    has_file = os.path.exists(CONFIG_FILE)
    source = os.path.basename(CONFIG_FILE) if has_file else "内置 DEFAULTS（未找到配置文件）"
    log(f"定时器启动：{describe_plan(cfg)}  [{source}]")
    warn = config_permission_warning()
    if warn:
        log(warn)

    defaults_cfg = normalize_config({})
    seen_file = has_file
    after = None
    announced = None
    while not STOP.is_set():
        try:
            file_cfg = load_config(strict=False)
        except ValueError as e:
            log(f"配置无效：{e}；等待修正…")
            if not _nap(POLL_SECONDS):
                break
            continue
        if file_cfg is not None:
            seen_file = True
            cfg = file_cfg
        elif seen_file:
            log("配置文件已删除，定时器退出")
            break
        else:
            cfg = defaults_cfg

        if not cfg["enabled"]:
            announced = None
            if not _nap(POLL_SECONDS):
                break
            continue

        now = datetime.datetime.now()
        slot = next_trigger(cfg["times"], cfg["days"], now, grace=GRACE_SECONDS, after=after)
        if slot is None:
            if not _nap(POLL_SECONDS):
                break
            continue
        if slot != announced:
            log(f"下一次触发：{slot:%Y-%m-%d %H:%M}（{describe_plan(cfg)}）")
            announced = slot
        due = (slot - now).total_seconds()
        if due > 0:
            if not _nap(min(due, POLL_SECONDS)):
                break
            continue

        after = slot
        jitter = int(cfg.get("jitter") or 0)
        if jitter > 0:
            delay = random.uniform(0, jitter)
            log(f"随机抖动 {delay:.0f}s")
            if not _nap(delay):
                break
        log(f"到点触发 {slot:%Y-%m-%d %H:%M}")
        runlog, _ = _run_logger(log, f"daemon-{slot:%H%M}", enabled=not a.no_log)
        _log_run_header(runlog, cfg, trigger=f"{slot:%Y-%m-%d %H:%M}")
        try:
            outcome, detail = run_with_retries(cfg, runlog)
        except KeyboardInterrupt:
            runlog("收到中断；本地状态已落盘，未交完的记录可用 school.py resume 续跑")
            _log_run_footer(runlog, "interrupted")
            return 130
        except Exception as e:  # noqa: BLE001
            detail = core.redact(str(e))
            runlog(f"执行异常：{detail}")
            _log_run_footer(runlog, "failed", detail)
            raise
        runlog(f"本次结果：{outcome}" + (f"（{detail}）" if detail else ""))
        _log_run_footer(runlog, outcome, detail)
        after = max(after, datetime.datetime.now())
        if a.once:
            break
        if outcome == "unresolved":
            log("记录未交完：后续时刻会先尝试续跑；不可续的记录会跳过，等人工核实")
    log("定时器退出")
    return 0


def cmd_run(a) -> int:
    base = _logger(a)
    log, _ = _run_logger(base, "run", enabled=not a.no_log)
    cfg, err = _load_for_command()
    if err:
        print(f"配置文件无效，按命令行参数执行：{err}", file=sys.stderr)
        cfg = normalize_config({})
    try:
        cfg = _merge_overrides(cfg, a)
    except ValueError as e:
        print(f"参数无效：{e}", file=sys.stderr)
        log(f"参数无效：{e}")
        _log_run_footer(log, "invalid", str(e))
        return 2
    warn = config_permission_warning()
    if warn:
        log(warn)
    _log_run_header(log, cfg)
    try:
        outcome, detail = run_with_retries(cfg, log)
    except KeyboardInterrupt:
        log("收到中断；本地状态已落盘，未交完的记录可用 school.py resume 续跑")
        _log_run_footer(log, "interrupted")
        return 130
    except Exception as e:  # noqa: BLE001
        detail = core.redact(str(e))
        log(f"执行异常：{detail}")
        _log_run_footer(log, "failed", detail)
        raise
    log(f"本次结果：{outcome}" + (f"（{detail}）" if detail else ""))
    _log_run_footer(log, outcome, detail)
    return 0 if outcome in ("ok", "resumed") else 1


def cmd_status(a) -> int:
    print(f"配置文件：{CONFIG_FILE}")
    has_file = os.path.exists(CONFIG_FILE)
    try:
        cfg = effective_config()
    except ValueError as e:
        cfg = None
        print(f"  状态：无效（{e}）")
    if cfg:
        print(f"  来源：{os.path.basename(CONFIG_FILE) if has_file else '内置 DEFAULTS（未找到配置文件）'}")
        print(f"  计划：{describe_plan(cfg)}")
        print(f"  启用：{'是' if cfg['enabled'] else '否'}")
        phone, password = credentials(cfg)
        print(f"  登录：手机号 {core.mask_phone(phone) if phone else '未配置'}"
              f" / 密码 {'已配置' if password else '未配置'}")
        print(f"  网页监听：{cfg['web_host']}:{cfg['web_port']}")
        nxt = next_trigger(cfg["times"], cfg["days"]) if cfg["enabled"] else None
        print(f"  下一次触发：{nxt:%Y-%m-%d %H:%M}" if nxt else "  下一次触发：无")
    warn = config_permission_warning()
    if warn:
        print("  " + warn)

    session = core.load_session()
    if session.get("sid"):
        print(f"会话：有（{core.mask_phone(session.get('phone'))}，"
              f"保存于 {session.get('saved_at') or '未知'}）")
    else:
        print("会话：无（可填写 config.json 手机号/密码，或运行 autoact.py login --sms）")

    state = core.load_run_state()
    print(f"本地记录：{state.get('status') or '无'}"
          + (f"  record_id={state.get('record_id')}" if state.get("record_id") else ""))
    if state:
        print(f"  已跑 {core.run_moving_ms(state) // 1000}s / 剩余 {core.run_remaining_ms(state) // 1000}s"
              f"  可续跑：{'是' if core.run_resumable(state) else '否'}"
              f"  未收尾：{'是' if core.run_unresolved(state) else '否'}")
        if core.run_rejected(state):
            print("  提示：服务端已判这条不合格，续跑不会成功；运行 school.py abandon 后重跑，"
                  "或 school.py resume --accept-invalid 强交")
        elif core.run_unresolved(state) and not core.run_resumable(state):
            print("  提示：结果不确定的记录不会自动重试；到小程序核实后运行 school.py abandon")

    print(f"日志：{LOG_FILE}")
    print(f"运行日志目录：{RUN_LOG_DIR}")
    _print_log_tail(5)
    return 0


def _print_log_tail(count: int):
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            tail = f.readlines()[-count:]
    except OSError:
        return
    if tail:
        print("最近日志：")
        for line in tail:
            print("  " + core.redact(line.rstrip()))


def cmd_cancel(a) -> int:
    removed = False
    for path in (CONFIG_FILE, CONFIG_FILE + ".tmp"):
        try:
            os.remove(path)
            removed = True
        except FileNotFoundError:
            pass
    if a.log:
        try:
            os.remove(LOG_FILE)
        except FileNotFoundError:
            pass
    if removed:
        print("已删除配置文件（含登录凭据）")
        print("正在运行的 daemon 会在下一次轮询（≤10s）后发现文件删除并退出")
    else:
        print("没有配置文件，无需处理")
    return 0


# ---------------- 命令行 ----------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="autoact.py",
        description="服务器端定时跑：配置手机号/密码自动登录，到点创建记录并提交",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  python autoact.py login --sms\n"
               "  python autoact.py schedule --at 06:30,19:00\n"
               "  python autoact.py daemon\n"
               "  python autoact.py run\n")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=None,
                        help=f"配置文件路径（默认 {DEFAULT_CONFIG}，也可用 HP_TRACK_CONFIG）")
    common.add_argument("--mileage", type=int, default=None, help="单次里程（米，最小 2000）")
    common.add_argument("--wait", type=int, default=None, help="跑步时长（秒，0=按服务端配速自动）")
    common.add_argument("--jitter", type=int, default=None, help="到点后随机延迟上限（秒）")
    common.add_argument("--max-attempts", type=int, default=None, help="失败重试次数（默认 2）")
    common.add_argument("--retry-delay", type=int, default=None, help="重试间隔（秒，默认 300）")
    common.add_argument("--accept-invalid", action="store_true", default=None,
                        help="预校验不合格也提交（谨慎）")
    common.add_argument("--strict-area", action="store_true", default=None,
                        help="点位不在校区边界内时中止")
    common.add_argument("--no-area", action="store_true", default=None,
                        help="不做校区边界检查")
    common.add_argument("--log-file", default=None, help="日志文件路径（默认数据目录/autoact.log）")
    common.add_argument("--no-log", action="store_true", help="不写日志文件")
    common.add_argument("--quiet", action="store_true", help="不打印到控制台")

    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("login", parents=[common], help="登录并保存会话（默认用配置密码）")
    p.add_argument("--sms", action="store_true", help="交互式短信验证码登录")
    p.add_argument("--phone", default=None, help="手机号（默认取 config.json / HP_TRACK_PHONE）")

    p = sub.add_parser("schedule", parents=[common], help="写入/修改触发计划")
    p.add_argument("--at", action="append", default=None,
                   help="触发时刻 HH:MM，可重复或用逗号分隔（如 07:30,19:00）")
    p.add_argument("--runs", type=int, default=None,
                   help="每天跑几次（按 --window 均分；与 --at 互斥）")
    p.add_argument("--window", default=None,
                   help="均分窗口 HH:MM-HH:MM（默认 06:30-21:30）")
    p.add_argument("--days", action="append", default=None,
                   help="星期范围：mon-fri / 1-5 / all；不填保持原值，首次默认每天")
    p.add_argument("--enable", dest="disable", action="store_false", default=None, help="启用计划")
    p.add_argument("--disable", dest="disable", action="store_true", help="停用计划（保留配置）")

    p = sub.add_parser("daemon", parents=[common], help="前台常驻，按计划触发")
    p.add_argument("--once", action="store_true", help="跑完下一次触发就退出")

    sub.add_parser("run", parents=[common], help="立即执行一次（仍遵守未收尾保护）")
    sub.add_parser("status", parents=[common], help="查看配置、会话与本地记录")

    p = sub.add_parser("cancel", parents=[common], help="删除配置文件")
    p.add_argument("--log", action="store_true", help="同时删除日志文件")
    return ap


def _install_sigterm():
    """SIGTERM 只置停止位：不打断正在跑的提交，等它结束后退出。"""

    def handler(signum, frame):
        STOP.set()

    try:
        signal.signal(signal.SIGTERM, handler)
    except (AttributeError, ValueError, OSError):
        pass


def main(argv=None) -> int:
    _force_utf8_stdio()
    _install_sigterm()
    a = build_parser().parse_args(argv)
    set_config_path(a.config)
    handlers = {"login": cmd_login, "schedule": cmd_schedule, "daemon": cmd_daemon,
                "run": cmd_run, "status": cmd_status, "cancel": cmd_cancel}
    try:
        return handlers[a.cmd](a)
    except KeyboardInterrupt:
        print("\n已中断；本地状态已落盘，未交完的记录可用 school.py resume 续跑")
        return 130


if __name__ == "__main__":
    sys.exit(main())
