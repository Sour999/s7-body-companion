#!/bin/sh
# openwrt-dnat.sh —— 在 OpenWrt（fw3 / fw4 通用）上把秤的云端连接劫持到本地代理
#
# 用法（路由器 SSH 里先改下面 3 个变量，或直接内联传参）：
#   SCALE_IP=192.168.100.50 PROXY_IP=192.168.100.1 sh openwrt-dnat.sh install
#   sh openwrt-dnat.sh show
#   sh openwrt-dnat.sh remove
#
# 变量：
#   SCALE_IP   秤在局域网里的 IP（务必在 DHCP 里给它静态租约）
#   PROXY_IP   跑 s7_proxy.py 的主机 IP（装在本路由器上就填路由器 LAN IP）
#   S7_PORT    云端端口，默认 30101
#   CLOUD_IP   原云端 IP，默认 106.14.93.199；留空表示不限目的 IP
#
# 实现：用 uci 的 redirect(DNAT) + nat(SNAT hairpin)，与 fw3/fw4 原生兼容，
#       不手写 nft/iptables 规则，reload 和重启后都由 firewall 自己恢复。
#       目标在本机时 conntrack 会自动还原回包源地址，hairpin SNAT 仅在代理
#       位于同网段的另一台主机时才需要，脚本会自动判断。

set -eu

SCALE_IP="${SCALE_IP:-192.168.100.50}"
PROXY_IP="${PROXY_IP:-192.168.100.1}"
S7_PORT="${S7_PORT:-30101}"
CLOUD_IP="${CLOUD_IP-106.14.93.199}"
RULE=redirect
SNAT=snat_hairpin
SRC_ZONE="${SRC_ZONE:-lan}"
DST_ZONE="${DST_ZONE:-lan}"

need_uci() {
    command -v uci >/dev/null 2>&1 || { echo "错误：请在 OpenWrt 上运行本脚本" >&2; exit 1; }
}

lan_ip() {
    uci -q get network.lan.ipaddr || ip -4 addr show br-lan 2>/dev/null \
        | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -1
}

install_rules() {
    need_uci
    if [ -n "$(uci changes firewall 2>/dev/null)" ]; then
        echo "警告：firewall 有未提交的改动，建议先 uci commit firewall 或 uci revert firewall" >&2
    fi

    backup="/tmp/firewall-backup-$(date +%Y%m%d-%H%M%S)"
    uci export firewall > "$backup" 2>/dev/null || true
    echo "防火墙配置已备份到 $backup"

    local_lan="$(lan_ip)"

    echo "秤 IP        : $SCALE_IP"
    echo "代理主机 IP  : $PROXY_IP"
    echo "端口         : $S7_PORT"
    echo "原云端 IP    : ${CLOUD_IP:-（不限）}"
    echo "路由器 LAN IP: $local_lan"

    # 1) DNAT：秤发往云端的 TCP 改投本地代理
    uci -q delete "firewall.$RULE" || true
    uci set "firewall.$RULE=redirect"
    uci set "firewall.$RULE.name=s7-proxy-dnat"
    uci set "firewall.$RULE.target=DNAT"
    uci set "firewall.$RULE.family=ipv4"
    uci set "firewall.$RULE.proto=tcp"
    uci set "firewall.$RULE.src=$SRC_ZONE"
    uci set "firewall.$RULE.dest=$DST_ZONE"
    uci set "firewall.$RULE.src_ip=$SCALE_IP"
    uci set "firewall.$RULE.src_dport=$S7_PORT"
    [ -n "$CLOUD_IP" ] && uci set "firewall.$RULE.src_dip=$CLOUD_IP"
    uci set "firewall.$RULE.dest_ip=$PROXY_IP"
    uci set "firewall.$RULE.dest_port=$S7_PORT"

    # 2) hairpin SNAT：仅当代理不是本机时才加
    uci -q delete "firewall.$SNAT" || true
    if [ "$PROXY_IP" != "$local_lan" ] && [ -n "$local_lan" ]; then
        echo "代理在另一台主机，追加 hairpin SNAT（源地址伪装为 $local_lan）"
        uci set "firewall.$SNAT=nat"
        uci set "firewall.$SNAT.name=s7-proxy-hairpin"
        uci set "firewall.$SNAT.target=SNAT"
        uci set "firewall.$SNAT.family=ipv4"
        uci set "firewall.$SNAT.proto=tcp"
        uci set "firewall.$SNAT.src=$SRC_ZONE"
        uci set "firewall.$SNAT.src_ip=$SCALE_IP"
        uci set "firewall.$SNAT.dest_ip=$PROXY_IP"
        uci set "firewall.$SNAT.dest_port=$S7_PORT"
        uci set "firewall.$SNAT.snat_ip=$local_lan"
    fi

    # 3) 语法自检后提交
    if command -v fw4 >/dev/null 2>&1; then
        fw4 check || { echo "fw4 校验失败，已回滚" >&2; uci revert firewall; exit 1; }
    fi
    uci commit firewall
    /etc/init.d/firewall reload
    sleep 1
    echo "--- 生效情况 ---"
    show_rules
}

remove_rules() {
    need_uci
    uci -q delete "firewall.$RULE" || true
    uci -q delete "firewall.$SNAT" || true
    uci commit firewall
    /etc/init.d/firewall reload
    echo "已移除劫持规则（代理程序与 measurements.jsonl 未删除）"
}

show_rules() {
    if command -v fw4 >/dev/null 2>&1; then
        nft list ruleset 2>/dev/null | grep -nE "s7-proxy|$S7_PORT" || echo "(未找到相关规则)"
    else
        iptables -t nat -S 2>/dev/null | grep -E "$S7_PORT" || echo "(未找到相关规则)"
    fi
    uci -q show firewall | grep -E "s7-proxy|$RULE|$SNAT" || true
}

case "${1:-}" in
    install) install_rules ;;
    remove)  remove_rules ;;
    show)    show_rules ;;
    *) echo "用法: sh $0 {install|remove|show}"; exit 1 ;;
esac
