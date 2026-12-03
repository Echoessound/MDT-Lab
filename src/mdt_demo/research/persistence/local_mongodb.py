"""Start the project's loopback replica set before opening the research repository."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from pymongo import MongoClient
from pymongo.errors import ConnectionFailure, OperationFailure

from .config import StorageConfig

LOG = logging.getLogger("uvicorn.error")
SET_NAME = "mdt-rs"
DEFAULT_PORT = 27018


def _managed_port(uri: str) -> int | None:
    """Only a plain local connection to our named set is eligible for management."""
    try:
        parts = urlsplit(uri)
        options = parse_qs(parts.query, strict_parsing=True, keep_blank_values=True)
        if (parts.scheme == "mongodb" and parts.netloc in
                {f"127.0.0.1:{parts.port}", f"localhost:{parts.port}"}
                and parts.path in ("", "/") and not parts.fragment
                and options in ({"replicaSet": [SET_NAME]},
                                {"replicaSet": [SET_NAME], "directConnection": ["true"]})):
            return parts.port
    except ValueError:
        pass
    return None


def _hello(client):
    try:
        return client.admin.command("hello")
    except ConnectionFailure:
        return None


def _wait_primary(client, port, *, directory=None, process=None):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        hello = _hello(client)
        if hello:
            if hello.get("setName") == SET_NAME and hello.get("isWritablePrimary"):
                return
            if not (hello.get("setName") == SET_NAME or hello.get("isreplicaset")):
                raise RuntimeError(f"端口 {port} 上的实例不是项目所需的 {SET_NAME} 副本集。")
            if directory is not None and hello.get("isreplicaset"):
                # Recover even if the previous launcher exited just before initiation.
                # Another service on the port must never be reconfigured.
                opts = client.admin.command("getCmdLineOpts")["parsed"]
                if (opts.get("storage", {}).get("dbPath") == str(directory)
                        and opts.get("replication", {}).get("replSet") == SET_NAME):
                    try:
                        client.admin.command("replSetInitiate", {
                            "_id": SET_NAME, "members": [{"_id": 0, "host": f"127.0.0.1:{port}"}],
                        })
                    except OperationFailure as exc:
                        if exc.code not in (23, 109):  # AlreadyInitialized / ConfigurationInProgress
                            raise
                    directory = None
        elif process and process.poll() is not None:
            raise RuntimeError(f"本机 mongod 启动失败，请查看数据目录的 mongod.log，并检查端口 {port}。")
        time.sleep(.25)
    raise RuntimeError(f"本机 MongoDB 未在 45 秒内成为可写主节点，请检查端口 {port} 和副本集状态。")


def _launch_native(directory, port):
    executable = shutil.which("mongod")
    if not executable:
        raise RuntimeError("启动本机库需要 mongod。请安装 MongoDB Community 或配置 Docker Compose。")
    directory.mkdir(parents=True, exist_ok=True)
    LOG.info("正在启动本机 MongoDB，端口 %s，数据目录 %s", port, directory)
    return subprocess.Popen(
        [executable, "--dbpath", str(directory), "--port", str(port), "--bind_ip", "127.0.0.1",
         "--replSet", SET_NAME, "--logpath", str(directory / "mongod.log"), "--logappend"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _has_compose_volume(root):
    """Recognize a previous Compose installation, even after compose down."""
    if not shutil.which("docker"):
        return False
    try:
        config = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=root,
                                capture_output=True, check=True, timeout=5)
        volume = json.loads(config.stdout)["volumes"]["mdt_mongodb"]["name"]
        result = subprocess.run(["docker", "volume", "inspect", volume], cwd=root,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return result.returncode == 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return False


def ensure_local_mongodb(config: StorageConfig, output_dir: Path, project_root: Path, *, data_dir: Path | None = None):
    """Reuse a writable set or launch one. Return the child only if we started mongod.

    The database outlives the API so reloads and other local clients retain their connection.
    Custom URIs are externally managed by default. Explicit native mode can select a test port.
    """
    mode = config.startup
    if config.backend != "mongodb" or mode == "external":
        return None
    if mode not in {"auto", "native", "docker"}:
        raise ValueError("MDT_MONGODB_STARTUP 须为 auto、native、docker 或 external。")
    port = _managed_port(config.uri)
    if mode == "auto" and port != DEFAULT_PORT:
        return None
    if not port or (mode == "docker" and port != DEFAULT_PORT):
        raise ValueError("自动启动需要本机 mdt-rs 连接，Docker 使用 27018。自管连接请选择 external。")

    with MongoClient("127.0.0.1", port, directConnection=True, serverSelectionTimeoutMS=700,
                     connectTimeoutMS=700, socketTimeoutMS=3000) as client:
        directory = (data_dir or output_dir / "mongodb").resolve()
        docker_marker = output_dir / ".mongodb-compose"
        if _hello(client):
            _wait_primary(client, port, directory=directory if mode != "docker" else None)
            # Remember the store behind an already-running endpoint as well. This
            # matters when a machine has both an older native directory and a Docker volume.
            if port == DEFAULT_PORT and data_dir is None:
                try:
                    opts = client.admin.command("getCmdLineOpts")["parsed"]
                except OperationFailure as exc:
                    if exc.code == 13:  # A healthy external instance can restrict administrative inspection.
                        return None
                    raise
                db_path = opts.get("storage", {}).get("dbPath")
                if db_path == str(directory):
                    docker_marker.unlink(missing_ok=True)
                elif db_path in (None, "/data/db") and (mode == "docker" or _has_compose_volume(project_root)):
                    output_dir.mkdir(parents=True, exist_ok=True)
                    docker_marker.touch()
            return None
        if mode == "auto":
            if docker_marker.exists():
                mode = "docker"
            elif (directory / "WiredTiger").exists():
                mode = "native"
            elif _has_compose_volume(project_root) or not shutil.which("mongod"):
                mode = "docker"
            else:
                mode = "native"

        if mode == "docker":
            try:
                subprocess.run(["docker", "compose", "up", "-d", "--wait", "mongodb"],
                               cwd=project_root, check=True, timeout=240)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError("MongoDB 启动失败。请检查 Docker 引擎、Compose 和项目的 mongodb 服务。") from exc
            _wait_primary(client, port)
            output_dir.mkdir(parents=True, exist_ok=True)
            docker_marker.touch()
            return None

        process = _launch_native(directory, port)
        try:
            _wait_primary(client, port, directory=directory, process=process)
        except BaseException:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=30)
            raise
        if data_dir is None:
            docker_marker.unlink(missing_ok=True)
        return process if process.poll() is None else None
