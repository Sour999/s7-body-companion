# 斐讯 S7 / S7PE：云端透传 + 本地留档（派健康与 HA 兼得）

原厂固件不认域名，直接 TCP 连写死的云端 IPv4（`106.14.93.199:30101`，明文、无 TLS、
无设备认证）。所以劫持只能在**目的 IP + 端口**这一层做 DNAT。

本目录的方案不是「模拟云端」而是**原样转发**：

```
秤 ──TCP──> 路由器 DNAT ──> s7_proxy.py ──原样字节转发──> 真实云端 ──> 派健康 App
                                    └── 旁路解析 0x8062 ──> JSONL / MQTT → HA
```

- 派健康照旧收到数据，App 照旧显示（云端那条路完全没被改动）
- 本地同时留一份原始体重 + 六路阻抗，可进 Home Assistant
- 回包**一个字节都不改写**，所以不会像「假云端」那样让秤超时或掉线

> 文件：`s7_proxy.py`（代理，纯标准库）、`config.example.json`、`docker-compose.yml`（10.0.0.120 容器部署）、
> `s7-dnat.sh` + `s7-dnat.service`（本机 DNAT 与开机自启）、`openwrt-dnat.sh`（备用：OpenWrt 侧 DNAT）、
> `test_e2e.py`（离线自检）

---

## 1. 先在本机验证（不需要秤）

```bash
python3 s7_proxy.py --self-test      # 用真实抓包帧校验解析器
python3 test_e2e.py                  # 假秤→代理→假云端，验证字节透传与留档
```

两条都应 PASS。`--self-test` 期望输出 `体重=69.55kg 体脂=16.51%`。

## 2. 确认云端地址（很重要）

派健康 2026-03 恢复支持后可能换过服务器。**先用下面任一种方式确认秤实际连哪：**

```bash
# 方式 A：在爱快上抓（爱快「系统监控 → 抓包」或 SSH 进后台）
#   过滤：tcp and port 30101，筛掉目的地址 10.0.0.120 的（那些是我们自己的流量）
tcpdump -i any -n "tcp and port 30101"
```

```bash
# 方式 B：代理已跑起来但 upstream 填错时，日志会打印秤原本想连的地址
#   [10.0.0.xx:51234] 秤原本想连 1.2.3.4:30101 —— 请把 upstream 改成它
```

把确认到的地址写进 `config.json` 的 `upstream_host` / `upstream_port`。

## 3. 配置并启动

```bash
cp config.example.json config.json
# 改 upstream_host / height_cm / sex / data_file / mqtt / devices
docker compose up -d            # 部署在 10.0.0.120 用这个
# 或者直接跑：python3 s7_proxy.py --config config.json
```

日志出现 `监听 0.0.0.0:30101 → 云端 x.x.x.x:30101` 即就绪。

**按设备匹配（多人共用一个秤）**：`config.json` 的 `devices` 里按秤的 MAC 配置名字、
身高、性别，MAC 不区分大小写、`-` 与 `:` 等价：

```json
"devices": {
  "aa:bb:cc:dd:ee:ff": { "name": "主卫", "height_cm": 172, "sex": "male" }
}
```

未登记的秤回落到顶层的 `height_cm` / `sex` / `device_name`。MAC 可从首次称重的日志
或 `measurements.jsonl` 里抄。MQTT 会按 MAC 分开发到 `s7/proxy/<mac_slug>/state`，
同时保留一个总的 `s7/proxy/state`。

HA 接入：`config.json` 里 `mqtt.enabled` 改 `true` 并填 broker，装 `paho-mqtt`
（`pip install paho-mqtt`），会自动 MQTT Discovery 出体重 / 体脂率 / 第六路阻抗 / BMI。
同一人 2 分钟内重复称同重量会自动去重。

## 4. 劫持 —— 当前实际部署（已在实机验证通过）

### 4.0 为什么不用「爱快 DNAT」

实测结论：**爱快自定义 NAT（`network nat` dnat）在 LAN→LAN 场景下不工作**。
按目的地址 `106.14.93.199:30101` 匹配、改投 `10.0.0.120:30101`，在 `.120` 上
`tcpdump -i any` 抓包 **0 个包**——规则匹配上了，但包被直接丢弃。
试过 `in/out = lan1/any`、`lan1/lan1`、`any/any`，以及把源地址改成单个 IP，全部无效。
对照组：禁用规则后 `.123` 直连云端 30ms 就通，说明正常转发路径是好的。

所以劫持拆成两层，各做一件它擅长的事：

| 位置 | 做什么 |
|---|---|
| **爱快 10.0.0.1** | 分流规则（five-tuple, `type=1` LAN 转发）：把**其他主机**发往云端的 TCP 30101 送到 `10.0.0.120` |
| **10.0.0.120** | 本机 `PREROUTING` DNAT：到达本机、目的仍是云端 IP 的包，转到 `127.0.0.1:30101` 交给代理 |

### 4.1 爱快侧

**分流规则**（`routing stream five-tuple`，id=9，名 `体重秤转发`）：

| 项目 | 值 |
|---|---|
| type | `1`（LAN 转发，不是选 WAN 出口） |
| 源地址 | `10.0.0.1-10.0.0.119,10.0.0.121-10.0.0.254` |
| 目的地址:端口 | `106.14.93.199:30101`，协议 `tcp` |
| 下一跳 | `10.0.0.120` |
| interface | **留空**（type=1 时填了会报 `3001 参数错误: tagname`） |

**源地址必须排除 `10.0.0.120`**，这是不回环的唯一保证：代理自己要连云端，
如果它的出站也命中这条规则，就会被送回自己 → DNAT 到本地 → 代理再连云端 →
无限循环。实测这个回环一次能刷出上万条垃圾记录，并因线程耗尽把容器打成
`ExitCode=137`。

> 爱快两个坑：备注字段不接受空格和点号（`2005 Invalid characters`）；
> 规则名必须是中文，纯英文名会被拒（`3001 参数错误: tagname`）。

### 4.2 代理主机侧（10.0.0.120，Proxmox 上的 Ubuntu 20.04 虚拟机）

```bash
mkdir -p /srv/s7-proxy && cd /srv/s7-proxy
cp config.example.json config.json      # 填 upstream_host、devices 的 MAC
docker compose up -d                     # 必须 host 网络，见 compose 内注释
sudo sh s7-dnat.sh apply                 # 本机 DNAT + route_localnet
sudo sh s7-dnat.sh show                  # 核对
```

`/etc/sysctl.d/99-s7-dnat.conf` 持久化 `route_localnet=1`（不设这个，
内核会丢弃 DNAT 到 127.0.0.1 的转发包）；`s7-dnat.service`（oneshot）负责
开机自动 apply，已 `systemctl enable`。

`s7-dnat.sh` 默认 `CLOUD_IP=106.14.93.199 S7_PORT=30101 IFACE=ens18`，
可用环境变量内联覆盖。撤销用 `sudo sh s7-dnat.sh remove`。

> **为什么容器一定要 `network_mode: host`**：bridge 网络下包会先过 docker 自己的
> DNAT/MASQUERADE，和本机 DNAT 抢规则顺序。

> **不需要 SNAT 伪装回包**：流量全程经过爱快（爱快转发时会把源改成自己的 LAN IP
> `10.0.0.1`），回程必然再经爱快，conntrack 能正常还原，不存在「同网段二层直回
> 导致源地址不对被秤丢弃」的问题。

> **OpenClash 不受影响**：DNAT 走 nat 表 PREROUTING，先于 tproxy 规则生效。

<details>
<summary>备用：秤在 OpenWrt 网段（192.168.100.x）</summary>

```bash
SCALE_IP=192.168.100.50 PROXY_IP=192.168.100.1 S7_PORT=30101 \
  sh openwrt-dnat.sh install
sh openwrt-dnat.sh show
```

脚本兼容 fw3 / fw4，并把规则挂成 firewall include，`/etc/init.d/firewall reload`
和重启后自动恢复。撤销用 `sh openwrt-dnat.sh remove`。
</details>

## 5. 验证

1. 踩一次秤 → `docker logs -f s7-proxy` 出现 `测量 Phicomm S7(xx:..) 60.50kg z6=486.2Ω 体脂=18.2%`
2. `wc -l /srv/s7-proxy/measurements.jsonl` 加 1
3. **静置 1 分钟再看条数**——如果自己在涨，说明回环了，立刻
   `docker stop s7-proxy` 并检查爱快分流规则的源地址是否排除了 `10.0.0.120`
4. 打开派健康 App 拉取一次 → 新记录应正常出现（说明云端链路完好）
5. HA 里 `sensor` 实体出现数值（若启用 MQTT）

不踩秤也能自测（把 `--self-test` 用的那帧原样发一遍，应落一条 69.55kg）：

```bash
# 在任意 10.0.0.x 主机上（源地址需在爱快分流规则的范围内，即非 10.0.0.120）
python3 -c "
import socket
h='55aa00400000000100000001b4e62d0f4439ffffffffffff00008062017c0000'
h+='00000400330005000301001b2b0604fe04fe04fe04fe04fe125500000000e748'
f=bytes.fromhex(h)                      # 64 字节，解码态
s=socket.socket(); s.settimeout(6)
s.connect(('106.14.93.199',30101))      # 爱快会把它转到 10.0.0.120
s.sendall(bytes(b^0x55 for b in f))     # 线上是整帧 XOR 0x55
"
```

预期：日志出现 `测量 Phicomm S7(b4:e6:2d:0f:44:39) 69.55kg ... 体脂=16.51%`，
JSONL 加 1 条。

## 6. 取舍与已知限制

| 项目 | 说明 |
|---|---|
| 派健康体脂 | 仍由云端算，是原厂值；本地 `fat_percent` 是 Sun 2003 单通道估算，两者会不同 |
| 云端随时变 | 派健康若再次改地址或加 TLS/认证，转发会失效——届时日志会显示连不上，改 `upstream` 或改回刷机路线 |
| 依赖 10.0.0.120 常开 | 代理挂了秤就传不上去（云端收不到，但秤本地会重试）。compose 已设 `restart: unless-stopped` |
| 隐私 | 数据同时进云端和本地。只要不想上传，就走 phicomm-s7d 的「假云端」路线 |
| 多人识别 | 本地不区分用户；HA 侧按体重区间分人（同 `phicomm-s7-hermes-bridge` 的做法） |

## 7. 与其它路线的对比

| 路线 | 派健康 App | 体脂来源 | 是否拆机 |
|---|---|---|---|
| 本方案（透传代理） | ✅ 正常 | 云端 + 本地估算 | 否 |
| phicomm-s7d（假云端） | ❌ 断 | 本地估算 | 否 |
| phicomm-s7-ha（刷固件） | ❌ 断 | 秤端 8 电极 + 本地算 | 是，首次 TTL |

拿到 HA 后接苹果健康：Body Scale Sync（免费）或 Health Assistant Link 读 HA 实体写入
HealthKit，同步链路详见 [`s7-body-companion/README.md`](../s7-body-companion/README.md)
的「数据同步」一节。
