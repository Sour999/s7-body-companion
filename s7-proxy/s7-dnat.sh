#!/bin/sh
# s7-dnat.sh —— 在 10.0.0.120 上把「发往云端的连接」引到本地代理
#
# 架构（最终确定）：
#   秤 → 爱快(静态路由 106.14.93.199/32 → 10.0.0.120) → 本机 PREROUTING DNAT
#      → 本地 127.0.0.1:30101 (s7_proxy) → 云端
#
# 为什么不需要 host-dnat.sh 的 SNAT：
#   爱快在转给 .120 时已经做了 SNAT，源地址变成 10.0.0.1，
#   回程必须经爱快，爱快 conntrack 会自动还原，不存在同网段二层直回的问题。
#
# 用法：sh s7-dnat.sh apply | remove | show

set -eu

CLOUD_IP="${CLOUD_IP:-106.14.93.199}"
S7_PORT="${S7_PORT:-30101}"
IFACE="${IFACE:-ens18}"

apply_rules() {
    # 允许 DNAT 到 127.0.0.1（默认内核会丢弃指向回环的转发包）
    sysctl -qw "net.ipv4.conf.$IFACE.route_localnet=1"
    sysctl -qw "net.ipv4.conf.all.route_localnet=1"

    iptables -t nat -C PREROUTING -i "$IFACE" -p tcp -d "$CLOUD_IP" \
        --dport "$S7_PORT" -j DNAT --to-destination "127.0.0.1:$S7_PORT" 2>/dev/null || \
    iptables -t nat -A PREROUTING -i "$IFACE" -p tcp -d "$CLOUD_IP" \
        --dport "$S7_PORT" -j DNAT --to-destination "127.0.0.1:$S7_PORT"

    echo "DNAT 已应用: $CLOUD_IP:$S7_PORT → 127.0.0.1:$S7_PORT (入接口 $IFACE)"
}

remove_rules() {
    iptables -t nat -D PREROUTING -i "$IFACE" -p tcp -d "$CLOUD_IP" \
        --dport "$S7_PORT" -j DNAT --to-destination "127.0.0.1:$S7_PORT" 2>/dev/null || true
    echo "DNAT 已移除"
}

show_rules() {
    echo "--- route_localnet ---"
    sysctl "net.ipv4.conf.$IFACE.route_localnet" "net.ipv4.conf.all.route_localnet" 2>/dev/null
    echo "--- nat PREROUTING ---"
    iptables -t nat -S PREROUTING | grep -E "$CLOUD_IP|$S7_PORT" || echo "(未找到规则)"
}

case "${1:-}" in
    apply)  apply_rules ;;
    remove) remove_rules ;;
    show)   show_rules ;;
    *) echo "用法: sh $0 {apply|remove|show}"; exit 1 ;;
esac
