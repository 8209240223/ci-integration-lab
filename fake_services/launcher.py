"""真实依赖启动器：用 subprocess 起一个真的 Flask 服务。

这段代码是整个实验里最像「真实工程」的部分，所以单独放一个模块并写清楚
每一步为什么必须这么干。它被 tests/conftest.py 里的 fixture 调用。
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

# 这个文件在 fake_services/ 下，仓库根是它的上一层。
# 子进程的 cwd 和 PYTHONPATH 都要指向仓库根，`python -m fake_services.xxx` 才找得到包。
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class GatewayStartupError(RuntimeError):
    """服务没起来。把子进程的 stderr 一起带出来，否则排查时只能靠猜。"""


@dataclass
class RunningGateway:
    """一个正在运行的服务句柄。"""

    process: subprocess.Popen
    base_url: str
    port: int

    def stop(self) -> None:
        """停服务。分三步：先礼后兵，最后确保真的死掉。"""
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # terminate 在 Windows 上不一定立刻生效，强制杀。
            self.process.kill()
            self.process.wait(timeout=10)


def _wait_until_ready(
    base_url: str,
    process: subprocess.Popen,
    timeout: float,
    stderr_path: Path,
) -> None:
    """轮询 /healthz，直到服务应答或超时。

    为什么轮询健康检查而不是 sleep 固定秒数：
    固定 sleep 在慢机器上不够、在快机器上白等；而且服务如果启动就崩了，
    sleep 完再发请求只会得到一个让人误解的 ConnectionRefused。
    """
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None

    while time.monotonic() < deadline:
        # 子进程已经退出，说明它自己崩了，没必要再等。
        if process.poll() is not None:
            stderr = _read_tail(stderr_path)
            raise GatewayStartupError(
                f"网关进程提前退出（code={process.returncode}）。stderr 尾部：\n{stderr}"
            )
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        time.sleep(0.05)

    raise GatewayStartupError(
        f"网关在 {timeout}s 内没有就绪（{base_url}），最后一次错误：{last_error!r}"
    )


def _read_tail(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "<无法读取 stderr 文件>"
    return text[-limit:] if text else "<空>"


def _port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    """端口探测：能绑上说明空闲。仅用于诊断，不参与分配。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def start_gateway(
    work_dir: Path,
    timeout: float = 30.0,
    extra_env: dict[str, str] | None = None,
) -> RunningGateway:
    """启动网关子进程，返回句柄。

    work_dir 用来放端口文件和 stderr 日志，测试里传 tmp_path。
    端口由子进程自己绑定后写进端口文件——父进程不猜端口，避免竞态。
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    port_file = work_dir / "gateway.port"
    stderr_path = work_dir / "gateway.stderr.log"
    stderr_file = stderr_path.open("w", encoding="utf-8")

    cmd = [
        sys.executable,
        "-m",
        "fake_services.run_gateway",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--port-file",
        str(port_file),
    ]

    env = None
    # 子进程是独立解释器，不会继承 pytest 的 pythonpath 设置，
    # 所以必须显式把项目根目录塞进 PYTHONPATH，否则
    # `python -m fake_services.run_gateway` 会报 ModuleNotFoundError。
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(PROJECT_ROOT), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    if extra_env:
        env.update(extra_env)

    process = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        env=env,
        # Windows 上不新开进程组，terminate() 才能干净地结束子进程。
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if port_file.exists():
                text = port_file.read_text(encoding="utf-8").strip()
                if text:
                    port = int(text)
                    break
            if process.poll() is not None:
                raise GatewayStartupError(
                    f"网关进程启动即退出（code={process.returncode}）。"
                    f"stderr 尾部：\n{_read_tail(stderr_path)}"
                )
            time.sleep(0.05)
        else:
            raise GatewayStartupError(
                f"{timeout}s 内没拿到端口号，端口文件：{port_file}"
            )

        base_url = f"http://127.0.0.1:{port}"
        _wait_until_ready(base_url, process, timeout, stderr_path)
        return RunningGateway(process=process, base_url=base_url, port=port)
    except Exception:
        # 启动失败也必须把进程收掉，否则它会一直占着端口，下次测试更诡异。
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        raise
    finally:
        stderr_file.close()
