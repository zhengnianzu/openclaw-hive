#!/usr/bin/env python3
"""数据面透传代理（开发机本地）

背景
----
控制面（198.51.100.10:30081）已有公网入口，可以从开发机直连；但**数据面**地址
`cluster_ingress_addr`（如 http://198.51.100.20:30082）是 SDK 从控制面 route 里拿到
的私网地址，开发机没有路由，TCP 直接 SYN 超时。

SDK 的客户端没有"数据面地址覆写"配置，但它对**控制面和数据面**的请求都认
`global.proxy_url`（仅支持 http/ws 方案，见 env_sdk/transport/proxy.py）。
于是这里起一个本地 HTTP 前置代理，把 SDK 发来的绝对 URI 请求转到隧道端口：

    开发机 SDK ──proxy_url──▶ 127.0.0.1:3128（本文件）
                              └─ 命中 dataplane 规则 ─▶ 127.0.0.1:13082（SSH 隧道）
                                                        └─▶ 跳板机 ─▶ 198.51.100.20:30082

要点
----
* 请求行从 absolute-form 改写成 origin-form（`GET http://h:p/x` → `GET /x`），
  但**不改 Host 头**——数据面 openresty 网关按 Host 路由（同 JUMPHOST_PROXY_HANDOFF.md §4.1）。
* 不做响应解析，握手后一律裸管道双向转发。因此 WebSocket Upgrade（SDK 的 exec
  走 ws）和长连接天然可用。
* **控制面要走 `--route <控制面>=direct` 显式放行**：SDK 控制面的 httpx 客户端
  （controlplane.py `_get_controlplane_http_client`）只吃 `proxy=proxy_url`，
  **完全不读 `no_proxy`**（且 `trust_env=False`，环境变量也不认），所以只要配了
  proxy_url，控制面流量必然经过本代理。控制面本来就直连可达，让它去上海兜一圈
  纯属浪费，还会把"控制面可用性"绑死在隧道上。

用法
----
    python3 scripts/dp_proxy.py                       # 默认 127.0.0.1:3128
    python3 scripts/dp_proxy.py --listen-port 3128 \
        --route 198.51.100.20:30082=127.0.0.1:13082   # 可重复
    python3 scripts/dp_proxy.py --route 203.0.113.10:30081=direct   # 跳过隧道直连
"""

from __future__ import annotations

import argparse
import socket
import socketserver
import sys
import threading
import urllib.parse

BUFFER = 65536
CONNECT_TIMEOUT = 20.0


def log(msg: str) -> None:
    print(f"[dp_proxy] {msg}", flush=True)


def parse_hostport(text: str, default_port: int = 80) -> tuple[str, int]:
    text = text.strip()
    if text.startswith("["):  # [::1]:80
        host, _, rest = text[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else default_port
        return host, port
    if text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        if port_text.isdigit():
            return host, int(port_text)
    return text, default_port


def socks5_connect(
    proxy_host: str, proxy_port: int, host: str, port: int, timeout: float
) -> socket.socket | None:
    """通过 SOCKS5（ssh -D 出来的）连到 host:port。无第三方依赖。"""
    try:
        sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    except OSError as exc:
        log(f"SOCKS {proxy_host}:{proxy_port} 连不上: {exc}")
        return None
    try:
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")  # VER=5, NMETHODS=1, NO-AUTH
        if sock.recv(2) != b"\x05\x00":
            raise OSError("SOCKS5 不接受 no-auth")
        try:  # IP 字面量用 ATYP=1，主机名交给远端解析（ATYP=3）
            req = b"\x05\x01\x00\x01" + socket.inet_aton(host) + port.to_bytes(2, "big")
        except OSError:
            raw = host.encode()
            req = b"\x05\x01\x00\x03" + bytes([len(raw)]) + raw + port.to_bytes(2, "big")
        sock.sendall(req)
        head = sock.recv(4)
        if len(head) < 4 or head[1] != 0:
            raise OSError(f"SOCKS5 拒绝: reply={head[1] if len(head) > 1 else '?'}")
        atyp = head[3]
        skip = {1: 4, 4: 16}.get(atyp)
        if skip is None:
            skip = sock.recv(1)[0]
        sock.recv(skip + 2)
        sock.settimeout(None)
        return sock
    except OSError as exc:
        log(f"SOCKS {host}:{port} 失败: {exc}")
        sock.close()
        return None


def relay(a: socket.socket, b: socket.socket) -> None:
    """把 a 的字节原样搬到 b，任一方向 EOF/出错就关闭两端。"""
    try:
        while True:
            data = a.recv(BUFFER)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Handler(socketserver.StreamRequestHandler):
    server: "ProxyServer"

    # 【必须自己读头】StreamRequestHandler 默认 rbufsize=-1,即 self.rfile 是**带缓冲**
    # 的文件对象。readline() 会一次 recv 一大块,把 POST body 的前几 KB 一起吞进 Python
    # 缓冲里;那部分字节随后只留在缓冲中、永远不会被转发给上游,上游就一直等 body 直到
    # 超时。现象:所有带 body 的请求(建箱 POST、文件上传)卡死,而不带 body 的 GET 一切
    # 正常 —— 实测同一个 POST 直连 200/秒级,走本代理 100% 超时。
    # 2026-10-12 实测:POST /api/v1/sandboxes 直连 → 秒回 200;走 127.0.0.1:3128 → 15s 无响应。
    # 因此这里不用 self.rfile,改用 _read_head() 自己 recv,并把多读到的字节原样转发。
    rbufsize = 0
    MAX_HEAD_BYTES = 64 * 1024

    def handle(self) -> None:
        try:
            lines, pending = self._read_head()
            if not lines:
                return
            method, target, version = self._split_request_line(lines[0].encode("latin-1"))
            headers = lines[1:]
        except OSError:
            return

        if method == "CONNECT":
            self._handle_connect(target, pending)
            return

        host, port, origin_target = self._resolve_target(method, target, headers)
        if host is None:
            self._reply(400, "dp_proxy: cannot determine upstream target")
            return

        upstream = self.server.dial(host, port)
        if upstream is None:
            self._reply(502, f"dp_proxy: upstream {host}:{port} unreachable")
            return

        with upstream:
            head = f"{method} {origin_target} {version}\r\n" + "".join(
                h + "\r\n" for h in headers
            ) + "\r\n"
            try:
                upstream.sendall(head.encode("latin-1"))
                if pending:
                    # _read_head 多读进来的 body 前缀:不发出去就等于把 body 掐掉一截
                    upstream.sendall(pending)
            except OSError:
                return
            t = threading.Thread(target=relay, args=(self.connection, upstream), daemon=True)
            t.start()
            relay(upstream, self.connection)
            t.join(timeout=5)

    # ---------- request parsing ----------

    def _read_head(self) -> tuple[list[str], bytes]:
        """读请求行+头,返回 (非空行列表, 已多读进来的 body 前缀)。

        第二个返回值是**原始字节**,调用方必须原样转发给上游 —— 见类注释。
        """
        buf = b""
        while b"\r\n\r\n" not in buf and b"\n\n" not in buf:
            chunk = self.connection.recv(BUFFER)
            if not chunk:
                break
            buf += chunk
            if len(buf) > self.MAX_HEAD_BYTES:
                raise OSError("request head too large")
        sep = b"\r\n\r\n" if b"\r\n\r\n" in buf else b"\n\n"
        head_bytes, _, pending = buf.partition(sep)
        lines = [ln.rstrip(b"\r").decode("latin-1") for ln in head_bytes.split(b"\n")]
        return [ln for ln in lines if ln], pending

    def _split_request_line(self, raw: bytes) -> tuple[str, str, str]:
        parts = raw.decode("latin-1").rstrip("\r\n").split(" ")
        if len(parts) != 3:
            raise OSError("bad request line")
        return parts[0].upper(), parts[1], parts[2]

    def _resolve_target(
        self, method: str, target: str, headers: list[str]
    ) -> tuple[str | None, int, str]:
        """返回 (上游主机, 上游端口, 改写后的 origin-form 请求目标)。"""
        if target.lower().startswith(("http://", "https://")):
            parsed = urllib.parse.urlparse(target)
            host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
            origin = urllib.parse.urlunparse(
                ("", "", parsed.path or "/", parsed.params, parsed.query, parsed.fragment)
            )
            return host, port or 80, origin

        # origin-form：目标只能从 Host 头推断
        host_header = next(
            (h.split(":", 1)[1].strip() for h in headers if h.lower().startswith("host:")),
            None,
        )
        if not host_header:
            return None, 0, target
        host, port = parse_hostport(host_header)
        return host, port, target

    def _handle_connect(self, target: str, pending: bytes = b"") -> None:
        host, port = parse_hostport(target)
        upstream = self.server.dial(host, port)
        if upstream is None:
            self._reply(502, f"dp_proxy: CONNECT {host}:{port} unreachable")
            return
        try:
            self.connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        except OSError:
            upstream.close()
            return
        with upstream:
            if pending:
                # 客户端把 CONNECT 之后的首包一起发过来时,别丢
                try:
                    upstream.sendall(pending)
                except OSError:
                    upstream.close()
                    return
            t = threading.Thread(target=relay, args=(self.connection, upstream), daemon=True)
            t.start()
            relay(upstream, self.connection)
            t.join(timeout=5)

    def _reply(self, code: int, text: str) -> None:
        body = text.encode()
        try:
            self.connection.sendall(
                f"HTTP/1.1 {code} X\r\nContent-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
        except OSError:
            pass


class ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    # socketserver 默认监听队列只有 5。并发建箱时瞬时连接数远超它 → 内核静默丢 SYN
    # → 客户端按初始 RTO(~1s) 重传，表现为 1s 起步的延迟、3~10s 突发、~60s 超时族。
    # 2026-09-16 实测（只读 GET 扫，仅改这一个值）：24 并发中位 1312ms→316ms；
    # 400 并发 288/400(72%)→400/400(100%)。见 memory/hive-200-concurrency-bottleneck.md。
    request_queue_size = 2048

    def __init__(
        self,
        addr,
        routes: dict[tuple[str, int], tuple[str, int] | None],
        socks: tuple[str, int] | None = None,
    ):
        self.routes = routes
        self.socks = socks
        self.hits: dict[str, int] = {}
        super().__init__(addr, Handler)

    def dial(self, host: str, port: int) -> socket.socket | None:
        """命中 --route 按规则走（值为 direct 则跳过隧道直连）；配了 SOCKS 且非本机
        地址则走 SOCKS；否则直连。"""
        # 【自我回环保护】目标是本代理自己 → 直接拒。
        # 否则"代理连自己"会形成一条不断加深的连接链:2026-10-13 实测稳态 ~2200 条/s
        # 新建连接(99.9% 都是它自己)、400 线程、日志一天涨 ~8GB;发一个指向自己的请求
        # 做验证,3 秒内线程从 404 涨到 3924(见 /tmp/dp_proxy.log 与 bugfix 归档文档)。
        # 这种请求没有任何合法语义(本代理是正向代理,上游不可能是它自己)。
        if (host, port) == (self.server_address[0], self.server_address[1]):
            log(f"REFUSE self-dial {host}:{port} (目标是代理自己)")
            return None

        if (host, port) in self.routes:
            mapped = self.routes[(host, port)]
            if mapped is None:  # --route TARGET=direct：显式绕开隧道
                return self._direct(host, port, label=f"{host}:{port} direct (bypass)")
            dial_host, dial_port = mapped
            label = f"{host}:{port} -> {dial_host}:{dial_port}"
            try:
                sock = socket.create_connection((dial_host, dial_port), timeout=CONNECT_TIMEOUT)
            except OSError as exc:
                log(f"FAIL {label}: {exc}")
                return None
            sock.settimeout(None)
            self._count(label)
            return sock

        if self.socks and not _is_loopback(host):
            sock = socks5_connect(*self.socks, host, port, CONNECT_TIMEOUT)
            if sock is not None:
                self._count(f"{host}:{port} via socks://{self.socks[0]}:{self.socks[1]}")
            return sock

        return self._direct(host, port, label=f"{host}:{port} direct")

    def _direct(self, host: str, port: int, *, label: str) -> socket.socket | None:
        try:
            sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
        except OSError as exc:
            log(f"FAIL {label}: {exc}")
            return None
        sock.settimeout(None)
        self._count(label)
        return sock

    def _count(self, label: str) -> None:
        self.hits[label] = self.hits.get(label, 0) + 1
        log(f"OPEN {label} (#{self.hits[label]})")


def _is_loopback(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"} or host.startswith("127.")


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="SDK 数据面透传代理")
    p.add_argument("--listen-host", default="127.0.0.1")
    p.add_argument("--listen-port", type=int, default=3128)
    p.add_argument(
        "--socks",
        metavar="HOST:PORT",
        default="127.0.0.1:11080",
        help="上游 SOCKS5（ssh -D 开出来的）；除 --route 命中和本机地址外都走它。"
        "传 none 表示不用 SOCKS、全部直连",
    )
    p.add_argument(
        "--route",
        action="append",
        default=[],
        metavar="TARGET=LOCAL|direct",
        help="目标 host:port 的走向（优先级最高），可重复。LOCAL 为本地隧道 host:port；"
        "写 direct 表示跳过隧道直连（控制面用这个，省得绕跳板机一圈）",
    )
    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    routes: dict[tuple[str, int], tuple[str, int] | None] = {}
    for item in args.route:
        if "=" not in item:
            print(f"bad --route {item!r}, expect TARGET=LOCAL|direct", file=sys.stderr)
            return 2
        target_text, local_text = item.split("=", 1)
        if local_text.strip().lower() == "direct":
            routes[parse_hostport(target_text)] = None
        else:
            routes[parse_hostport(target_text)] = parse_hostport(local_text)

    socks = None if args.socks in ("", "none", "None") else parse_hostport(args.socks)

    srv = ProxyServer((args.listen_host, args.listen_port), routes, socks)
    log(f"listening on {args.listen_host}:{args.listen_port}")
    for t, l in routes.items():
        log(f"route {t[0]}:{t[1]} -> " + ("direct（跳过隧道）" if l is None else f"{l[0]}:{l[1]}"))
    log(f"upstream SOCKS5: {socks[0]}:{socks[1]}" if socks else "upstream SOCKS5: 无（全部直连）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("bye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
