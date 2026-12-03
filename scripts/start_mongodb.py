"""Start the local project replica set in the foreground, or reuse a running set."""
import argparse
from pathlib import Path

from mdt_demo.research.persistence.config import StorageConfig
from mdt_demo.research.persistence.local_mongodb import ensure_local_mongodb

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="本机 mongod 数据目录，默认为 outputs/mongodb")
    args = parser.parse_args()
    process = ensure_local_mongodb(StorageConfig(startup="native"), ROOT / "outputs", ROOT, data_dir=args.data_dir)
    if process is None:
        print("MDT MongoDB 已就绪：127.0.0.1:27018 / mdt-rs")
        return
    try:
        print("MDT MongoDB 已就绪。Ctrl+C 停止此实例。", flush=True)
        process.wait()
    except KeyboardInterrupt:
        pass
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=30)


if __name__ == "__main__":
    main()
