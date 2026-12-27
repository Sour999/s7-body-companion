# s7-body-companion

斐讯 S7 / S7PE 体脂秤的「云端 + 本地」兼得方案：**不拆机、不改秤端一个字节**，
派健康 App 照常用，同时本地留下完整的原始测量数据，并提供一个多用户体成分
分析面板 + Home Assistant 接入。

```
秤 ──TCP 30101──> 路由器分流/转发 ──> s7-proxy（透明转发，旁路解析）
                                        ├─→ 派健康云端（App 照常显示）
                                        └─→ measurements.jsonl（本地留档）
                                                   ↓
                                        s7-body 面板（网页 :8765）
                                                   ├─→ 网页看历史/改档案/重算
                                                   └─→ ha_export.py → Home Assistant
```

## 为什么是这个形态

原厂固件不解析域名，秤直接 TCP 连写死的云端 IPv4（`106.14.93.199:30101`，
明文、无 TLS）。秤只上传体重 + 6 路阻抗，体脂由云端拟合。常见的两条路都
有取舍：

| 路线 | 派健康 App | 是否拆机 | 说明 |
|---|---|---|---|
| **本仓库（透传代理）** | ✅ 正常 | 否 | 云端收到的字节与直连完全一致 |
| 假云端（phicomm-s7d 类） | ❌ 断 | 否 | App 不再有新记录 |
| 刷固件（phicomm-s7-ha / zS7） | ❌ 断 | 是（TTL） | 需要拆机接线刷写 |

透传代理的关键：**回包一个字节都不改**，云端照常拟合体脂，本地旁路解析
0x8062 测量帧留档。

## 目录

```
s7-proxy/            透传代理（纯标准库，Python 3.8+）
  s7_proxy.py          TCP 透明转发 + 旁路解析 + JSONL 留档
  s7-dnat.sh           代理主机侧 DNAT（引流入代理）
  s7-dnat.service      systemd oneshot（开机自动 apply）
  openwrt-dnat.sh      备用：秤在 OpenWrt 网段时用
  docker-compose.yml   容器部署（必须 host 网络）
  config.example.json  配置模板（按 MAC 区分多设备）
  test_e2e.py          离线端到端测试

s7-body-companion/   体成分分析面板
  app.py               HTTP + JSON API + 后台监视器
  bodycalc.py          体成分算法库（三模型中位数）
  ha_export.py         HA command_line 传感器导出
  mqtt_push.py         MQTT Discovery 推送（预留，默认未启用）
  templates/index.html 前端（Chart.js 本地加载）
  data/users.example.json  成员档案示例
```

## 快速开始

### 1. 透传代理

```bash
cd s7-proxy
cp config.example.json config.json    # 改 upstream_host / devices
docker compose up -d                  # 或 python3 s7_proxy.py --config config.json
sudo sh s7-dnat.sh apply              # 把发往云端的连接引到本机代理
```

验证：

```bash
python3 s7_proxy.py --self-test       # 解析器自检
python3 test_e2e.py                   # 端到端离线测试
```

踩一次秤 → `docker logs -f s7-proxy` 出现 `测量 xx 60.50kg z6=486.2Ω`，
`measurements.jsonl` 多一行，派健康 App 照常出现新记录。

### 2. 面板

```bash
cd s7-body-companion
pip install watchdog                  # 后台监视器（可选）
python3 app.py                        # 默认 :8765，可用 PORT 环境变量改
```

打开 `http://<代理主机IP>:8765`，添加成员（昵称、身高、出生年月、性别、
体重识别区间），之后称重自动按体重区间划归成员。

### 3. Home Assistant

用 `command_line` 集成，每分钟取最新值：

```yaml
command_line:
  - sensor:
      name: "S7 体重"
      command: "python3 /path/to/s7-body-companion/ha_export.py"
      value_template: "{{ value_json['values']['weight_kg'] }}"
      unit_of_measurement: "kg"
      device_class: weight
      state_class: measurement
      scan_interval: 60
```

> 取值必须用 `value_json['values']['xxx']` 方括号写法 ——
> `value_json.values.xxx` 会撞上字典的 `.values` 方法，状态会变 unknown。

共 13 个实体：体重、体脂率、BMI、去脂体重、肌肉量、骨量、水分率、蛋白质率、
内脏脂肪等级、BMR、代谢年龄、测算年龄、测量时间。

### 4. 数据同步：派健康 App 与苹果健康

**派健康 App（零配置，照常同步）**

透传架构下秤上传的字节原样到达派健康云端，云端照常拟合体脂——打开派健康 App
（或后台刷新）即可拉到每次称重的新记录，与未部署代理时**完全一致**，App 侧无需
任何改动。

**同步到苹果健康（HealthKit）**

本地方板的数据先进 Home Assistant，再由 iOS App 读取 HA 实体写入 HealthKit：

| iOS App | 费用 | 说明 |
|---|---|---|
| Body Scale Sync | 免费 | 读 Home Assistant 实体，自动写入苹果健康的体重 / 体脂等样本 |
| Health Assistant Link | 免费 | 同类方案，把 HA 传感器映射到 HealthKit |

完整链路：

```
秤 → s7-proxy → 本地面板 → HA（60s 轮询）→ iOS App → 苹果健康
```

只需在 iOS App 里选择 HA 的 `sensor.s7_ti_zhong`（体重）、`sensor.s7_ti_zhi_lv`
（体脂率）、`sensor.s7_bmi` 等实体并映射到 HealthKit 对应类别，之后每次称重
约 1 分钟内自动进苹果健康，无需开 App。

## 面板功能

| 功能 | 说明 |
|---|---|
| 多用户自动识别 | 按各成员体重区间自动划归，超区间进待认领区，可一键认领 |
| 成员档案管理 | 昵称、身高、出生年月、性别、识别范围 |
| 历史趋势 | 体重、体脂率（本地共识 vs 派健康双线）、BMI |
| 年龄口径 | 填出生年月而非静态年龄；历史记录用称重当天的年龄，可复现 |
| 算法 | Sun 2003 BIA / Gallagher 2000 / Deurenberg 1991 三模型中位数，抗离群 |

派生指标：去脂体重、肌肉量、骨量、水分率、蛋白质率、内脏脂肪等级、
BMR（Katch-McArdle）、代谢年龄（Harris-Benedict 反解）。

## 路由器侧劫持（要点）

劫持发生在**目的 IP + 端口**层（秤不查 DNS，DNS 劫持无效）。两种实测形态：

### 爱快（iKuai）

自定义 NAT 的 LAN→LAN DNAT 不可用（实测丢包）；用分流规则 five-tuple
`type=1`（LAN 转发）+ 下一跳指向代理主机，并在源地址中排除代理主机自身，
否则代理出站会被再次劫持形成回环。

### OpenWrt（参考设置）

用 `s7-proxy/openwrt-dnat.sh`，fw3 / fw4 通用：uci `redirect`（DNAT）+ 按需自动
追加 hairpin SNAT，不手写 nft/iptables 规则，`/etc/init.d/firewall reload` 和
重启后都由 firewall 自动恢复。

```bash
# SSH 进 OpenWrt，动手前先备份防火墙配置
uci export firewall > /tmp/firewall.backup

# 安装（变量可内联覆盖，默认值见脚本头注释）
SCALE_IP=192.168.100.50 PROXY_IP=192.168.100.1 \
  CLOUD_IP=106.14.93.199 S7_PORT=30101 \
  sh openwrt-dnat.sh install

sh openwrt-dnat.sh show      # 核对规则
sh openwrt-dnat.sh remove    # 撤销
```

| 变量 | 含义 | 说明 |
|---|---|---|
| `SCALE_IP` | 秤的局域网 IP | **务必先在 DHCP 给秤设静态租约**，否则秤换 IP 后源地址匹配失效 |
| `PROXY_IP` | 跑 s7_proxy.py 的主机 IP | 代理就装在路由器上填 LAN IP |
| `S7_PORT` | 云端端口 | 默认 `30101` |
| `CLOUD_IP` | 原云端 IP | 留空（`CLOUD_IP=`）表示不限目的 IP，只按端口劫持 |

要点：

- 代理在**另一台主机**时，脚本自动追加 hairpin SNAT（源伪装为路由器 LAN IP）——
  不加的话同网段二层直回，秤看到的回包源地址不对会丢包
- 代理就在**路由器本机**时不需要 SNAT，conntrack 自动还原回包源地址
- fw4 环境下脚本安装前先 `fw4 check` 语法自检，失败自动 `uci revert` 回滚
- 安装时会自动把当前 firewall 配置备份到 `/tmp/firewall-backup-*`

详细踩坑记录见 [`s7-proxy/README.md`](s7-proxy/README.md)。

## 已知限制

- 派健康体脂是厂商闭源算法，与本地三模型共识差 1–3 个百分点属正常
- 云端地址可能变化（日志会打印秤原本想连的地址，据此改 `upstream_host`）
- 代理挂了秤传不上去（秤本地会重试）；compose 已设 `restart: unless-stopped`
- 数据同时进云端和本地；只想要本地就把 upstream 指向黑洞并自建响应
- 兼容性基于 S7 / S7PE（CSM64F02 + CSU18MB86 + CS1258）实测与协议分析

## 协议要点（供二开）

- 线上形态：整帧 XOR 0x55；解码后 `55 aa` 头，长度 `[2:4]` 大端
- 测量帧 `0x8062` 共 64 字节：体重 `[43:45]` 大端 ÷100，六路阻抗 `[45:57]`
  小端 u16 ÷10，MAC `[12:18]`，Modbus CRC-16 覆盖 `[2:-4)`
- 命令：`0x8000` 建会话、`0x8062` 测量、`0x8052` 确认、`0x8090` 离线/历史

## License

MIT

## 致谢

本项目的协议理解与路线取舍站在这些开源项目的肩膀上：

- [Praepes/phicomm-s7-ha](https://github.com/Praepes/phicomm-s7-ha) — S7 硬件架构
  与 CSM64F02 / CS1258 逆向分析、刷固件路线的实现，本仓库的协议要点与
  三路线对比基于其成果
- [MoLu12138/phicomm-s7d](https://github.com/MoLu12138/phicomm-s7d) — 假云端本地
  服务器路线的参考实现，`0x8062` 测量帧的体重 / 六路阻抗字段偏移与其互为印证
- [dckiller51/bodymiscale](https://github.com/dckiller51/bodymiscale) — HA 体成分
  计算的先行项目，本地面板的体成分算法参考
