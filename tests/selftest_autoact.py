#!/usr/bin/env python3
"""selftest_autoact.py — 服务器版定时跑离线自测

不联网、不碰真实数据目录：验证配置解析、触发计算、凭据优先级、无凭据早退。

    python selftest_autoact.py
"""
import argparse
import datetime
import json
import os
import stat
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
HOME = tempfile.mkdtemp(prefix="hp-track-autoact-")
os.environ["HP_TRACK_HOME"] = HOME
os.environ["HP_TRACK_CONFIG"] = os.path.join(HOME, "config.json")
os.environ.pop("HP_TRACK_PHONE", None)
os.environ.pop("HP_TRACK_PASSWORD", None)

import autoact as A  # noqa: E402
import school_web as W  # noqa: E402

PASSED, FAILED = [], []


def check(name, cond, extra=""):
    (PASSED if cond else FAILED).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"   {extra}"))


def opts(**kw):
    base = {"mileage": None, "wait": None, "jitter": None, "max_attempts": None,
            "retry_delay": None, "accept_invalid": None, "strict_area": None, "no_area": None}
    base.update(kw)
    return argparse.Namespace(**base)


def raises(fn, *args, **kw):
    try:
        fn(*args, **kw)
    except ValueError as e:
        return str(e)
    return None


def case_parse():
    check("parse_times 单个", A.parse_times(["07:30"]) == ["07:30"])
    check("parse_times 逗号/补零/排序",
          A.parse_times(["19:00,7:05", "07:30", "7:05"]) == ["07:05", "07:30", "19:00"],)
    check("parse_times 非法时刻报错", raises(A.parse_times, ["25:00"]) is not None)
    check("parse_times 空列表报错", raises(A.parse_times, []) is not None)

    check("parse_days mon-fri", A.parse_days(["mon-fri"]) == [0, 1, 2, 3, 4])
    check("parse_days 1-7", A.parse_days(["1-7"]) == list(range(7)))
    check("parse_days 逗号+空格", A.parse_days(["sat, sun"]) == [5, 6])
    check("parse_days all", A.parse_days(["all"]) == list(range(7)))
    check("parse_days 空 = 每天", A.parse_days([]) == [])
    check("parse_days 反向区间报错", raises(A.parse_days, ["fri-mon"]) is not None)
    check("parse_days 未知名字报错", raises(A.parse_days, ["funday"]) is not None)


def case_next():
    t = ["07:30"]
    check("同一天还没到点",
          A.next_trigger(t, [], datetime.datetime(2024, 1, 1, 6, 0)) == datetime.datetime(2024, 1, 1, 7, 30))
    check("同一天已过点 → 明天",
          A.next_trigger(t, [], datetime.datetime(2024, 1, 1, 8, 0)) == datetime.datetime(2024, 1, 2, 7, 30))
    check("周内只跑工作日 → 周一",
          A.next_trigger(t, [0, 1, 2, 3, 4], datetime.datetime(2024, 1, 5, 8, 0))
          == datetime.datetime(2024, 1, 8, 7, 30))
    check("多个时刻取最近",
          A.next_trigger(["07:30", "19:00"], [], datetime.datetime(2024, 1, 1, 12, 0))
          == datetime.datetime(2024, 1, 1, 19, 0))
    check("grace 内补跑刚过的时刻",
          A.next_trigger(t, [], datetime.datetime(2024, 1, 1, 7, 30, 30), grace=60)
          == datetime.datetime(2024, 1, 1, 7, 30))
    check("无 grace 时不补跑",
          A.next_trigger(t, [], datetime.datetime(2024, 1, 1, 7, 30, 30))
          == datetime.datetime(2024, 1, 2, 7, 30))
    check("after 排除已触发时刻",
          A.next_trigger(t, [], datetime.datetime(2024, 1, 1, 7, 30, 30), grace=60,
                         after=datetime.datetime(2024, 1, 1, 7, 30))
          == datetime.datetime(2024, 1, 2, 7, 30))


def case_runs():
    check("均分 3 次（含两端）", A.expand_runs(3, "07:00-19:00") == ["07:00", "13:00", "19:00"],
          A.expand_runs(3, "07:00-19:00"))
    check("均分 2 次", A.expand_runs(2, "06:30-21:30") == ["06:30", "21:30"])
    check("1 次取窗口起点", A.expand_runs(1, "07:00-19:00") == ["07:00"])
    check("反向窗口报错", raises(A.expand_runs, 3, "19:00-07:00") is not None)
    check("窗口太窄报错", raises(A.expand_runs, 100, "07:00-07:02") is not None)
    check("窗口格式错误报错", raises(A.expand_runs, 3, "7点到19点") is not None)

    cfg = A.normalize_config({"runs": 3, "window": "07:00-19:00"})
    check("runs 展开到 times", cfg["times"] == ["07:00", "13:00", "19:00"], cfg["times"])
    check("describe_plan 显示每天次数", "3 次/日" in A.describe_plan(cfg), A.describe_plan(cfg))
    check("runs>0 缺窗口报错", raises(A.normalize_config, {"runs": 3, "window": ""}) is not None)


def case_config():
    try:
        os.remove(A.CONFIG_FILE)
    except FileNotFoundError:
        pass

    cfg = A.normalize_config({})
    check("默认无手机号/密码", cfg["phone"] == "" and cfg["password"] == "")
    check("默认时长自动", cfg["wait"] == 0)
    check("默认每天", cfg["days"] == [])
    check("无 config.json 时用 DEFAULTS", A.effective_config()["times"] == cfg["times"])

    cfg = A.normalize_config({
        "phone": "13800000000", "password": "p a s s", "at": ["07:30", "19:00"],
    })
    check("at 别名转 times", cfg["times"] == ["07:30", "19:00"], cfg["times"])
    check("手机号保留", cfg["phone"] == "13800000000")
    check("密码保留空格", cfg["password"] == "p a s s")
    check("at 字符串也支持", A.normalize_config({"at": "6:05"})["times"] == ["06:05"])
    check("runs 优先于 at",
          A.normalize_config({"runs": 2, "window": "07:00-19:00",
                              "at": ["06:00", "18:00"]})["times"] == ["07:00", "19:00"])
    check("strict/no_area 互斥",
          raises(A.normalize_config, {"strict_area": True, "no_area": True}) is not None)
    check("非法数字报错", raises(A.normalize_config, {"mileage": "abc"}) is not None)

    A.save_config(cfg)
    loaded = A.load_config()
    check("配置保存/读取一致", loaded == cfg, loaded)
    check("配置文件在指定路径", os.path.dirname(A.CONFIG_FILE) == HOME)
    check("保存后来源为 config.json", A.effective_config()["times"] == cfg["times"])

    with open(A.CONFIG_FILE, "w", encoding="utf-8-sig") as f:   # 记事本保存的带 BOM 文件
        json.dump({"times": ["07:45"]}, f)
    check("配置带 BOM 仍能读", A.load_config()["times"] == ["07:45"])
    A.save_config(cfg)

    merged = A._merge_overrides(loaded, opts(mileage=3000, jitter=120, no_area=True))
    check("命令行覆盖里程", merged["mileage"] == 3000)
    check("命令行覆盖抖动", merged["jitter"] == 120)
    check("命令行覆盖校区检查", merged["no_area"] is True)
    check("未覆盖项保持原值", merged["times"] == ["07:30", "19:00"])


def case_template():
    path = os.path.join(ROOT, "src", "config.example.json")
    check("配置模板存在", os.path.isfile(path), path)
    with open(path, encoding="utf-8-sig") as f:
        cfg = A.normalize_config(json.load(f))
    check("模板可解析", cfg["times"] == ["06:30"] and cfg["web_port"] == 8737, cfg["times"])
    check("模板是占位手机号", cfg["phone"] == "13800000000", cfg["phone"])


def case_web_port():
    cfg = A.normalize_config({"web_port": 8899})
    check("配置保留 web_port", cfg["web_port"] == 8899)
    check("web_port 越界回退 8737", A.normalize_config({"web_port": 70000})["web_port"] == 8737)
    A.save_config(cfg)
    check("网页读取配置端口", W._config_web_port() == 8899, W._config_web_port())
    os.environ["HP_TRACK_PORT"] = "9900"
    check("HP_TRACK_PORT 优先于配置", W._default_port() == 9900)
    os.environ.pop("HP_TRACK_PORT")
    check("环境变量移除后回退配置", W._default_port() == 8899)
    with open(A.CONFIG_FILE, "w", encoding="utf-8-sig") as f:
        json.dump({"web_port": 8898, "web_host": "0.0.0.0"}, f)
    check("网页读取带 BOM 的配置",
          W._config_web_port() == 8898 and W._config_web_host() == "0.0.0.0")
    A.save_config(cfg)
    check("--port 参数解析", W._port_arg("9901") == 9901)
    try:
        W._port_arg("70000")
        bad = False
    except Exception:  # noqa: BLE001
        bad = True
    check("非法端口被拒", bad)


def case_web_host():
    check("配置保留 web_host", A.normalize_config({"web_host": "0.0.0.0"})["web_host"] == "0.0.0.0")
    check("web_host 空回退", A.normalize_config({"web_host": "  "})["web_host"] == "127.0.0.1")
    A.save_config(A.normalize_config({"web_host": "0.0.0.0", "web_port": 8899}))
    check("网页读取配置 host", W._config_web_host() == "0.0.0.0")
    os.environ["HP_TRACK_HOST"] = "192.168.1.5"
    check("HP_TRACK_HOST 优先于配置", W._default_host() == "192.168.1.5")
    os.environ.pop("HP_TRACK_HOST")
    check("环境变量移除后回退配置 host", W._default_host() == "0.0.0.0")

    check("Host 解析 IPv4", W._split_host_header("192.168.1.10:8737") == ("192.168.1.10", 8737))
    check("Host 解析 IPv6", W._split_host_header("[::1]:8737") == ("::1", 8737))
    check("IP 主机放行", W._hostname_allowed("192.168.1.10"))
    check("陌生域名拒绝", not W._hostname_allowed("evil.example"))
    check("已知主机名放行", W._hostname_allowed("my-pc", {"my-pc"}))

    class FakeHandler:
        _origin_ok = W.Handler._origin_ok

        def __init__(self, host, origin=""):
            self.headers = {"Host": host, "Origin": origin}
            self.server = type("Server", (), {"server_port": 8737,
                                             "extra_hosts": {"my-pc"}})()

    check("局域网 Host 通过",
          FakeHandler("192.168.1.10:8737", "http://192.168.1.10:8737")._origin_ok())
    check("无 Origin 的本地工具通过", FakeHandler("192.168.1.10:8737")._origin_ok())
    check("跨站 Origin 拒绝",
          not FakeHandler("192.168.1.10:8737", "http://evil.example")._origin_ok())
    check("陌生 Host 拒绝", not FakeHandler("evil.example:8737")._origin_ok())
    check("端口不一致拒绝", not FakeHandler("192.168.1.10:9999")._origin_ok())


def case_credentials():
    cfg = A.normalize_config({"phone": "13800000000", "password": "pwd"})
    check("凭据来自配置", A.credentials(cfg) == ("13800000000", "pwd"), A.credentials(cfg))
    os.environ["HP_TRACK_PHONE"] = "13900000000"
    os.environ["HP_TRACK_PASSWORD"] = "env-pwd"
    check("环境变量优先", A.credentials(cfg) == ("13900000000", "env-pwd"), A.credentials(cfg))
    os.environ.pop("HP_TRACK_PHONE")
    os.environ.pop("HP_TRACK_PASSWORD")
    check("环境变量移除后回退配置", A.credentials(cfg) == ("13800000000", "pwd"))


def case_auth():
    lines = []

    def log(msg):
        lines.append(str(msg))

    try:
        os.remove(A.CONFIG_FILE)
    except FileNotFoundError:
        pass
    cfg = A.normalize_config({})
    message = ""
    try:
        A.ensure_client(cfg, log)
        raised = False
    except A.AuthProblem as e:
        message = str(e)
        raised = "config.json" in message
    check("无会话无凭据 → AuthProblem", raised)
    check("提示里给出配置/短信登录办法",
          "config.json" in message and "login --sms" in message, message)

    outcome, detail = A.execute_once(cfg, log)
    check("无会话无凭据 → invalid", outcome == "invalid", (outcome, detail))
    check("无会话无凭据 → 不产生本地记录", A.core.load_run_state() == {})

    started = time.time()
    outcome, _ = A.run_with_retries(A.normalize_config({"retry_delay": 300}), log)
    check("认证失败不进入重试等待", outcome == "invalid" and time.time() - started < 2, outcome)


class FakeSchool:
    """离线替身：验证会话复用/过期重登/密码错误三条路径。"""

    calls = []
    mode = "ok"

    def __init__(self, sid=None, uid=None):
        self.sid, self.uid = sid, uid

    def login_password(self, phone, password):
        FakeSchool.calls.append(("login_password", phone, password))
        if FakeSchool.mode == "bad":
            return {"code": 0, "message": "账号或密码不正确！"}
        self.sid, self.uid = "SID-NEW", 1001
        A.core.save_session({"sid": self.sid, "uid": self.uid, "phone": phone})
        return {"code": 1, "data": {"id": 1001, "iphone": phone}}

    def userinfo(self):
        FakeSchool.calls.append(("userinfo", self.sid))
        if self.sid == "SID-EXPIRED":
            return {"code": -2, "message": "登录已过期"}
        return {"code": 1, "data": {"id": 1001, "iphone": "13800000000",
                                    "min_pace": 5, "max_pace": 7}}


def case_login_flow():
    original = A.core.School
    A.core.School = FakeSchool
    cfg = A.normalize_config({"phone": "13800000000", "password": "secret-pwd"})
    logs = []
    try:
        for path in (A.core.SESSION_FILE, A.CONFIG_FILE):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

        FakeSchool.calls = []
        FakeSchool.mode = "ok"
        client, profile = A.ensure_client(cfg, logs.append)
        check("配置密码自动登录", client.sid == "SID-NEW" and profile.get("id") == 1001)
        check("确实调用密码登录",
              ("login_password", "13800000000", "secret-pwd") in FakeSchool.calls, FakeSchool.calls)
        check("登录后会话落盘", A.core.load_session().get("sid") == "SID-NEW")
        check("日志不含密码", all("secret-pwd" not in line for line in logs), logs)
        check("日志手机号打码", any("138****0000" in line for line in logs), logs)

        A.core.save_session({"sid": "SID-OK", "uid": 1001})
        FakeSchool.calls = []
        client, _ = A.ensure_client(cfg, logs.append)
        check("有效会话直接复用", client.sid == "SID-OK")
        check("复用时不再登录",
              not any(call[0] == "login_password" for call in FakeSchool.calls), FakeSchool.calls)

        A.core.save_session({"sid": "SID-EXPIRED", "uid": 1001})
        FakeSchool.calls = []
        client, _ = A.ensure_client(cfg, logs.append)
        check("过期会话后自动重登", client.sid == "SID-NEW", FakeSchool.calls)
        check("重登确实走了密码", any(call[0] == "login_password" for call in FakeSchool.calls))

        FakeSchool.mode = "bad"
        try:
            os.remove(A.core.SESSION_FILE)
        except FileNotFoundError:
            pass
        err = ""
        try:
            A.ensure_client(cfg, logs.append)
        except A.AuthProblem as e:
            err = str(e)
        check("密码错误 → AuthProblem", "账号或密码不正确" in err, err)
        check("错误信息不含密码", "secret-pwd" not in err, err)
    finally:
        A.core.School = original
        try:
            os.remove(A.core.SESSION_FILE)
        except FileNotFoundError:
            pass


def case_permissions():
    cfg = A.normalize_config({"phone": "13800000000", "password": "pwd"})
    A.save_config(cfg)
    if os.name != "posix":
        check("Windows 跳过权限检查", True)
        return
    mode = stat.S_IMODE(os.stat(A.CONFIG_FILE).st_mode)
    check("配置文件权限 600", mode == 0o600, oct(mode))
    os.chmod(A.CONFIG_FILE, 0o644)
    check("权限过宽会提示", "chmod 600" in A.config_permission_warning())
    os.chmod(A.CONFIG_FILE, 0o600)
    check("权限收紧后不再提示", A.config_permission_warning() == "")


def case_cli():
    ap = A.build_parser()
    a = ap.parse_args(["login", "--sms", "--phone", "13800000000"])
    check("login --sms 可解析", a.cmd == "login" and a.sms is True and a.phone == "13800000000")
    a = ap.parse_args(["schedule", "--runs", "3", "--window", "07:00-19:00", "--config", "x.json"])
    check("schedule --runs 可解析", a.runs == 3 and a.window == "07:00-19:00" and a.config == "x.json")
    a = ap.parse_args(["daemon", "--once"])
    check("daemon --once 可解析", a.once is True)


def case_runlog():
    base_dir = tempfile.mkdtemp(prefix="hp-track-base-")
    base = A.Logger(path=os.path.join(base_dir, "autoact.log"), echo=False)
    log, path = A._run_logger(base, "test", enabled=True)
    check("每次执行新建独立日志", bool(path) and os.path.isfile(path), path)
    log("hello run")
    A._log_run_header(log, A.normalize_config({"phone": "13800000000", "password": "secret-pwd"}))
    A._log_run_footer(log, "ok", "")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    check("运行日志有内容", "hello run" in text, text)
    check("运行日志含开始/结束", "执行开始" in text and "执行结束" in text, text)
    check("运行日志手机号打码", "138****0000" in text and "13800000000" not in text, text)
    check("运行日志不含密码", "secret-pwd" not in text, text)
    with open(base.path, encoding="utf-8") as f:
        check("主日志同步", "hello run" in f.read())

    log2, path2 = A._run_logger(base, "test", enabled=False)
    check("--no-log 不建运行日志", path2 == "" and log2 is base)


def case_run_state():
    base = {"status": "check_failed", "record_id": 123, "start_ms": 1, "duration_ms": 600000}
    rejected = dict(base, verdict="invalid")
    check("check_failed 仍可续跑", A.core.run_resumable(base))
    check("verdict=invalid 判为不合格", A.core.run_rejected(rejected))
    check("verdict=unknown 不算不合格", not A.core.run_rejected(dict(base, verdict="unknown")))
    check("created 不算不合格", not A.core.run_rejected(dict(base, status="created")))
    check("discarded 不算未收尾", not A.core.run_unresolved(dict(base, status="discarded")))
    view = W.run_state_view(rejected)
    check("前端状态带 rejected", bool(view) and view.get("rejected") is True)


def case_logger():
    path = os.path.join(tempfile.mkdtemp(prefix="hp-track-log-"), "autoact.log")
    log = A.Logger(path=path, echo=False)
    log("手机 13800000000 已就绪")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    check("日志脱敏手机号", "13800000000" not in text and "138****0000" in text, text)


def main():
    print("autoact 时刻/星期")
    case_parse()
    print("autoact 下一次触发")
    case_next()
    print("autoact 一天多次")
    case_runs()
    print("autoact 配置")
    case_config()
    print("autoact 配置模板")
    case_template()
    print("autoact 网页端口")
    case_web_port()
    print("autoact 局域网访问")
    case_web_host()
    print("autoact 凭据")
    case_credentials()
    print("autoact 认证早退")
    case_auth()
    print("autoact 登录流程")
    case_login_flow()
    print("autoact 权限")
    case_permissions()
    print("autoact 命令行")
    case_cli()
    print("autoact 运行日志")
    case_runlog()
    print("记录状态")
    case_run_state()
    print("autoact 日志")
    case_logger()
    print(f"\n{'=' * 46}\nPASS {len(PASSED)}  FAIL {len(FAILED)}")
    for f in FAILED:
        print("  FAILED:", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
