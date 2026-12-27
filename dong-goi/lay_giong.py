"""Tải cả hai bộ giọng về thư mục models rồi bỏ phần trùng."""
import os
import shutil
import sys
from pathlib import Path

target = Path(sys.argv[1]).resolve()
os.environ["HF_HOME"] = str(target)
from vieneu import Vieneu  # noqa: E402

for mode in ("fp32", "int8"):
    Vieneu(precision=mode, backend="onnx")
hub = target / "hub"
for repo in hub.glob("models--*"):
    plain = repo / "plain"
    shutil.copytree(repo / "snapshots", plain)
    shutil.rmtree(repo / "snapshots")
    shutil.rmtree(repo / "blobs", ignore_errors=True)
    plain.rename(repo / "snapshots")
shutil.rmtree(hub / "blobs", ignore_errors=True)
for path in target.iterdir():
    if path.name != "hub":
        shutil.rmtree(path) if path.is_dir() else path.unlink()
for path in sorted(target.rglob("*")):
    if path.is_file():
        print(f"{path.stat().st_size / 1e6:9.2f} MB  {path.relative_to(target)}")
