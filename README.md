# hp-track（服务器版）

校园跑本地客户端的最小服务器版本：只保留 Python 运行时代码，适合在 Linux 服务器上长期运行。
运行时零第三方依赖，只用标准库。

第一次使用、或者不熟悉命令行，请直接看 **[使用说明（照着做就行）](docs/使用说明.md)**。

## 文件

```
src/
  autoact.py    定时器 / 登录 / 跑量执行
  school.py     学校接口、鉴权、轨迹
  school_web.py 可选的网页管理服务（只监听 127.0.0.1）
  index.html    网页控制台页面
  pure_aes.py   纯标准库 AES
  config.json   本地配置（含手机号和密码，已被 .gitignore 忽略）
  config.example.json  配置模板（复制成 config.json 后填自己的信息）
tests/
  selftest_autoact.py   离线自测（不联网）
```

## 配置

先复制模板，再编辑 `src/config.json`：

```bash
copy src\config.example.json src\config.json   # Windows
cp src/config.example.json src/config.json     # Linux / macOS
```

```json
{
  "phone": "13800000000",
  "password": "你的密码",
  "times": ["06:30"],
  "web_host": "127.0.0.1",
  "web_port": 8737
}
```

- `times`：触发时刻（24 小时制）；一天多次就写多个时刻，也可以写成 `"at": ["06:30", "19:00"]`
- `web_host`：网页监听地址；`127.0.0.1` 只能本机访问，`0.0.0.0` 允许局域网访问
- `web_port`：网页管理端口（可选，默认 8737）
- 也可以写 `"runs": 3, "window": "07:00-19:00"`，按次数在窗口内均分
- 其余字段（里程 2000m、时长按配速自动、校区校验等）全部走内置 `DEFAULTS`，不需要写
- 不想把密码写进文件时，可用环境变量 `HP_TRACK_PHONE` / `HP_TRACK_PASSWORD` 覆盖
- 配置文件默认是 `src/config.json`；可用 `HP_TRACK_CONFIG` 或 `--config PATH` 指定，
  `--config` 要写在子命令后面，例如 `python src/autoact.py daemon --config /etc/hp-track/config.json`
- 文件里有密码，建议 `chmod 600`；`schedule` 保存时在 POSIX 上会自动设成 600

## 登录

优先级：有效 `session.json` → 配置里的手机号 + 密码 → 交互式短信。

```bash
python src/autoact.py login --sms    # 交互式短信验证码登录，会话写入 session.json
python src/autoact.py login          # 用配置里的手机号 + 密码登录
```

`school.py` 原有的 `login --sms` 仍保留：

```bash
python src/school.py login --phone <手机号> --sms
```

会话过期后，`daemon` / `run` 会自动用配置里的密码重新登录；没有配置密码时本次触发直接结束，
不会反复重试。短信登录适合首次登录或没有密码的场景。

## 运行

```bash
python src/autoact.py status              # 配置 + 会话 + 本地记录
python src/autoact.py run                 # 立即跑一次
python src/autoact.py daemon              # 前台常驻，按配置时刻触发
python src/autoact.py daemon --once       # 下一次触发跑完就退出
python src/autoact.py schedule --at 06:30,19:00
python src/autoact.py cancel              # 删除配置文件（含凭据）
```

## 网页管理（可选）

```bash
# 只允许本机访问
python src/school_web.py --host 127.0.0.1 --port 8737

# 允许同一局域网内的手机/电脑访问
python src/school_web.py --host 0.0.0.0 --port 8737 --no-browser
```

局域网访问用 `http://<服务器IP>:8737`，例如 `http://192.168.1.10:8737`。
服务器防火墙需要放行该端口；不要用域名访问，域名会被来源校验拒绝。

优先级：

- 监听地址：`--host` > `HP_TRACK_HOST` > `config.json` 的 `web_host` > `127.0.0.1`
- 端口：`--port` > `HP_TRACK_PORT` > `config.json` 的 `web_port` > `8737`

```bash
python src/school_web.py --host 0.0.0.0 --port 9000   # 命令行直接指定
HP_TRACK_PORT=9000 python src/school_web.py            # 端口用环境变量
```

如果不想开放到局域网，也可以保持默认回环监听，再用 SSH 隧道：

```bash
ssh -L 8737:127.0.0.1:8737 user@server
# 本地浏览器打开 http://127.0.0.1:8737
```

网页与定时器共用 `session.json`：定时器已经登录过的话，网页启动时会自动恢复会话；
也可以在网页里用密码或短信重新登录。`index.html` 与 `school_web.py` 放在同一目录即可。

> 局域网模式下，同一网络内能访问该端口的人都能打开控制台并操作当前已登录账号。
> 只在可信网络使用，不要把端口直接映射到公网。

### systemd

```ini
[Unit]
Description=hp-track
After=network-online.target

[Service]
WorkingDirectory=/opt/hp-track
ExecStart=/usr/bin/python3 /opt/hp-track/src/autoact.py daemon
Environment=HP_TRACK_HOME=/var/lib/hp-track
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

### cron

```cron
30 6 * * * cd /opt/hp-track && /usr/bin/python3 src/autoact.py run >> /var/log/hp-track.log 2>&1
```

## 日志

- 每次 `run` 执行、`daemon` 每次到点触发，都会新建一份独立日志：
  `<数据目录>/logs/YYYYmmdd-HHMMSS.<run|daemon-HHMM>.<pid>.log`
- 同一条日志同时汇总追加到 `<数据目录>/autoact.log`（超过 1 MB 轮转为 `.1`）
- 每份运行日志都带「执行开始 / 执行结束」，包含结果、`record_id` 与本地状态，便于逐次核对
- 自动保留最近 200 份运行日志，更早的会清理
- `--no-log` 关闭文件日志，只输出到控制台

## 数据与安全

- 配置文件默认在程序同目录（`src/config.json`），不受 `HP_TRACK_HOME` 影响
- 会话、记录状态、日志在数据目录：源码运行时默认是 `src/`，可用 `HP_TRACK_HOME` 改到可写目录
- `config.json`、`session.json`、`run_state.json`、`autoact.log`、`logs/` 都不入库
- 日志里的手机号会打码，密码不会写入日志
- 网页管理只监听回环地址；需要远程访问时用 SSH 隧道，不要把端口直接暴露到公网
- 未收尾保护仍然有效：上次记录能续就跑续跑；结果不确定（`create_unknown` / `finish_unknown`）就跳过，
  绝不自动多建一条记录；服务端明确判不合格的记录也不再自动续跑，需先 `school.py abandon`
  （网页点「已核实，清掉」）再重跑

## 测试

```bash
python tests/selftest_autoact.py    # 离线，不联网
```
