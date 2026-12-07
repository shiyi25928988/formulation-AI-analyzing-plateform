# -*- coding: utf-8 -*-
"""B08 前端服务器：静态 SPA + 五服务反代（标准库，零第三方依赖）。

    python web/serve.py                # demo 栈（五服务进程内拉起）+ 前端 :9090
    python web/serve.py --no-demo      # 仅前端反代（五服务自行另行启动）

路由：
    /                     → web/app/index.html（SPA）
    /app.js /styles.css   → 静态文件（限 web/app 目录内，防目录穿越）
    /api/{svc}/...        → 反代 http://127.0.0.1:{port}/...
      svc ∈ datahub | experiment | prediction | optimization | active_learning

反代不解析业务 payload（原样转发方法/体/头/状态码）——契约问题在服务层
暴露，不在代理层被吞掉。X-Tenant-Id / Idempotency-Key 由前端显式携带
（与 HTTP 契约一致：POST 必带，GET 需租户头）。
"""
from __future__ import annotations

import sys
import os
import threading
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from web.demo_stack import SERVICE_PORTS                      # noqa: E402

APP_DIR = Path(__file__).resolve().parent / "app"
WEB_PORT = 9090
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


def build_handler(ports: dict[str, int], *, with_demo: bool = True):
    """构造 Handler 类（ports: 服务名 → 上游端口）。"""

    class Handler(BaseHTTPRequestHandler):
        server_version = "adheform-web/0.1"

        def log_message(self, fmt, *args):    # noqa: A003  静默访问日志
            pass

        # ---- 反代 ---------------------------------------------------------

        def _upstream(self) -> tuple[str, str] | None:
            parts = self.path.split("/", 3)   # ['', 'api', svc, rest]
            if len(parts) < 3 or parts[1] != "api" or parts[2] not in ports:
                return None
            svc = parts[2]
            rest = parts[3] if len(parts) == 4 else ""
            return svc, f"http://127.0.0.1:{ports[svc]}/{rest}"

        def _proxy(self) -> bool:
            target = self._upstream()
            if target is None:
                return False
            svc, url = target
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            req = urllib.request.Request(url, data=body, method=self.command)
            for header in ("Content-Type", "X-Tenant-Id", "Idempotency-Key",
                           "Accept"):
                value = self.headers.get(header)
                if value:
                    req.add_header(header, value)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    payload = resp.read()
                    status = resp.status
                    ctype = resp.headers.get("Content-Type",
                                             "application/json")
            except urllib.error.HTTPError as exc:
                payload = exc.read()
                status = exc.code
                ctype = exc.headers.get("Content-Type", "application/json")
            except (urllib.error.URLError, ConnectionError, OSError):
                payload = (f'{{"type":"degraded","title":"服务不可达",'
                           f'"status":503,"detail":"{svc} 上游无响应'
                           f'（§16.3 降级：前端功能按可用性降级）",'
                           f'"instance":"{self.path}"}}').encode("utf-8")
                status = 503
                ctype = "application/json; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if body is None or self.command != "HEAD":
                self.wfile.write(payload)
            return True

        # ---- 静态 ---------------------------------------------------------

        def _static(self) -> bool:
            rel = self.path.split("?")[0].strip("/")
            if rel in ("", "index.html"):
                rel = "index.html"
            path = (APP_DIR / rel).resolve()
            if not str(path).startswith(str(APP_DIR)) or not path.is_file():
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"not found")
                return True
            ctype = CONTENT_TYPES.get(path.suffix, "application/octet-stream")
            payload = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return True

        def _handle(self) -> None:
            if self.path.startswith("/api/"):
                if self._proxy():
                    return
            elif self.command in ("GET", "HEAD"):
                if self._static():
                    return
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"title":"Not Found","status":404}')

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle

    return Handler


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    from web.demo_stack import build_demo_stack

    parser = argparse.ArgumentParser(description="adheform web 前端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=WEB_PORT)
    parser.add_argument("--no-demo", action="store_true",
                        help="不拉起 demo 栈（五服务自行启动，仅反代）")
    for svc, default in SERVICE_PORTS.items():
        parser.add_argument(f"--{svc.replace('_', '-')}-port", type=int,
                            default=default,
                            help=f"{svc} 上游端口（默认 {default}；端口被"
                                 "系统保留/占用时换一个）")
    args = parser.parse_args()

    upstreams = {svc: getattr(args, f"{svc}_port") for svc in SERVICE_PORTS}
    servers = []
    if not args.no_demo:
        stack = build_demo_stack()
        from datahub.service import make_server as dh_server
        from experiment.service import make_server as exp_server
        from prediction.service import make_server as pred_server
        from optimization.service import make_server as opt_server
        from active_learning.service import make_server as al_server

        specs = (
            (dh_server, {"store": stack["store"]}, upstreams["datahub"]),
            (exp_server, {"store": stack["store"]},
             upstreams["experiment"]),
            (pred_server, {"bundle": stack["prediction"].bundle,
                           "feature_factory": stack["factory"]},
             upstreams["prediction"]),
            (opt_server, {"predictor": stack["optimization"].predictor,
                          "proposer": stack["optimization"].proposer},
             upstreams["optimization"]),
            (al_server, {"service": stack["active_learning"]},
             upstreams["active_learning"]),
        )
        for make, kwargs, port in specs:
            srv = make(**kwargs, host=args.host, port=port)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            servers.append(srv)

    handler = build_handler(upstreams, with_demo=not args.no_demo)
    web = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"web 前端  http://{args.host}:{args.port}  （api 反代 → "
          f"{ {k: v for k, v in upstreams.items()} }）", flush=True)
    for srv in servers:
        print(f"  upstream {srv.server_address}", flush=True)
    try:
        web.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
