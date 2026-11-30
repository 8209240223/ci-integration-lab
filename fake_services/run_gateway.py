"""把支付网关作为一个真实进程启动。

测试 fixture 调它，而不是在测试进程里 import Flask 跑 TestClient——
后者骗不过「端口没监听」「进程起不来」这类问题。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from werkzeug.serving import make_server

from fake_services.payment_gateway import DEFAULT_DECLINE_OVER_CENTS, create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="启动校园卡实验用的假支付网关")
    parser.add_argument("--host", default="127.0.0.1")
    # 传 0 让操作系统分配空闲端口，避免并行跑测试时抢端口。
    parser.add_argument("--port", type=int, default=0)
    # 端口号写进这个文件，父进程轮询它即可，不用去解析子进程的 stdout。
    parser.add_argument("--port-file", required=True)
    parser.add_argument(
        "--decline-over-cents",
        type=int,
        default=DEFAULT_DECLINE_OVER_CENTS,
    )
    args = parser.parse_args()

    app = create_app(decline_over_cents=args.decline_over_cents)
    server = make_server(args.host, args.port, app, threaded=True)
    actual_port = server.server_port

    port_file = Path(args.port_file)
    port_file.parent.mkdir(parents=True, exist_ok=True)
    port_file.write_text(str(actual_port), encoding="utf-8")

    print(f"payment gateway listening on http://{args.host}:{actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
