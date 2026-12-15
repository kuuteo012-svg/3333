"""Dọn rác an toàn cho thư mục bot (Giai đoạn 2-E của kỹ năng tối ưu).

MẶC ĐỊNH CHỈ XEM TRƯỚC, không xóa gì. Muốn xóa thật phải thêm --apply (nên dừng bot trước).

    python cleanup_workspace.py                                  # xem trước __pycache__ / .pyc
    python cleanup_workspace.py --include-bak                    # thêm các file sao lưu *.bak*
    python cleanup_workspace.py --include-bak --include-archives # thêm logs/screenshots.zip nếu là bản sao
    python cleanup_workspace.py --include-bak --apply            # xóa thật

Chỉ xóa 3 nhóm:
  1. __pycache__/ và *.pyc                       (luôn nằm trong kế hoạch)
  2. file sao lưu có ".bak" trong tên            (cần --include-bak)
  3. logs/screenshots.zip                        (cần --include-archives, và chỉ khi nó thực sự là
                                                  bản nén của thư mục logs/screenshots/)

KHÔNG BAO GIỜ động tới: .env*, *.session*, cơ sở dữ liệu (*.db, *.db-wal, *.db-shm, *.sqlite),
mã nguồn/tài liệu (.py .bat .md .txt .json .csv .jsonl), và các thư mục data/, backups/, .git/,
edge_bot_profile/, môi trường ảo.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import zipfile
from dataclasses import dataclass, field

PROTECTED_DIRS = {
    ".git", ".venv", ".venv312", "venv", "env", "node_modules",
    "edge_bot_profile", "data", "backups",
}
# Hậu tố không bao giờ nằm trong kế hoạch xóa (so khớp đuôi cuối của tên file).
NEVER_DELETE_SUFFIXES = {
    ".py", ".bat", ".md", ".txt", ".json", ".csv", ".jsonl", ".env",
    ".db", ".sqlite", ".sqlite3", ".session", ".db-wal", ".db-shm", ".ini", ".toml", ".yml", ".yaml",
}
DUP_MATCH_RATIO = 0.9  # tỉ lệ tên file trong zip phải có mặt ở thư mục để coi là bản sao


@dataclass
class Item:
    path: str
    kind: str  # "dir" | "file"
    size: int
    reason: str


@dataclass
class Plan:
    root: str
    items: list[Item] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(i.size for i in self.items)


def _dir_size(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _is_protected_file(name: str) -> bool:
    low = name.lower()
    if low.startswith(".env") or ".session" in low or low == ".gitignore":
        return True
    return any(low.endswith(suf) for suf in NEVER_DELETE_SUFFIXES)


def _zip_is_copy_of_dir(zip_path: str, dir_path: str) -> tuple[bool, str]:
    """True nếu (gần như) mọi file trong zip đều có cùng tên ở thư mục dir_path."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = [os.path.basename(n) for n in zf.namelist() if not n.endswith("/")]
    except (zipfile.BadZipFile, OSError) as exc:
        return False, f"không đọc được zip ({exc})"
    if not members:
        return False, "zip rỗng"
    present = set(os.listdir(dir_path))
    hit = sum(1 for m in members if m in present)
    ratio = hit / len(members)
    return ratio >= DUP_MATCH_RATIO, f"{hit}/{len(members)} file trong zip có mặt ở {os.path.basename(dir_path)}/"


def plan_cleanup(root: str, include_bak: bool = False, include_archives: bool = False) -> Plan:
    root = os.path.abspath(root)
    plan = Plan(root=root)

    for base, dirs, files in os.walk(root, topdown=True, followlinks=False):
        # Cắt nhánh được bảo vệ và không đi vào symlink.
        keep = []
        for d in dirs:
            full = os.path.join(base, d)
            if os.path.islink(full):
                plan.notes.append(f"BỎ QUA (symlink): {full}")
                continue
            if d == "__pycache__":
                plan.items.append(Item(full, "dir", _dir_size(full), "__pycache__"))
                continue  # không đi sâu vào
            if d.lower() in PROTECTED_DIRS:
                continue
            keep.append(d)
        dirs[:] = keep

        for name in files:
            full = os.path.join(base, name)
            if os.path.islink(full):
                continue
            low = name.lower()
            if low.endswith(".pyc"):
                plan.items.append(Item(full, "file", os.path.getsize(full), ".pyc"))
                continue
            if include_bak and ".bak" in low:
                if _is_protected_file(name):
                    plan.notes.append(f"BỎ QUA (được bảo vệ): {full}")
                    continue
                plan.items.append(Item(full, "file", os.path.getsize(full), "file sao lưu .bak"))

    if include_archives:
        shots_dir = os.path.join(root, "logs", "screenshots")
        shots_zip = os.path.join(root, "logs", "screenshots.zip")
        if os.path.isfile(shots_zip) and not os.path.islink(shots_zip):
            if not os.path.isdir(shots_dir):
                plan.notes.append("BỎ QUA logs/screenshots.zip: không có thư mục logs/screenshots/ để đối chiếu")
            else:
                is_copy, why = _zip_is_copy_of_dir(shots_zip, shots_dir)
                if is_copy:
                    plan.items.append(Item(shots_zip, "file", os.path.getsize(shots_zip),
                                           f"bản nén trùng của thư mục ({why})"))
                else:
                    plan.notes.append(f"BỎ QUA logs/screenshots.zip: không chắc là bản sao ({why})")

    plan.items.sort(key=lambda i: -i.size)
    return plan


def _inside(root: str, path: str) -> bool:
    root = os.path.realpath(root)
    path = os.path.realpath(path)
    return path == root or path.startswith(root + os.sep)


def apply_plan(plan: Plan) -> tuple[int, int]:
    """Xóa các mục trong kế hoạch. Trả về (số mục đã xóa, số lỗi)."""
    done = errors = 0
    for item in plan.items:
        if not _inside(plan.root, item.path) or os.path.realpath(item.path) == os.path.realpath(plan.root):
            print(f"  TỪ CHỐI (ngoài thư mục gốc): {item.path}")
            errors += 1
            continue
        try:
            if item.kind == "dir":
                shutil.rmtree(item.path)
            else:
                os.remove(item.path)
            done += 1
        except OSError as exc:
            print(f"  LỖI khi xóa {item.path}: {exc}")
            errors += 1
    return done, errors


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.2f} MB"


def main(argv: list[str] | None = None) -> int:
    try:  # console Windows hay dùng bảng mã không có tiếng Việt
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--include-bak", action="store_true", help="thêm file sao lưu có '.bak' trong tên")
    ap.add_argument("--include-archives", action="store_true", help="thêm logs/screenshots.zip nếu là bản sao")
    ap.add_argument("--apply", action="store_true", help="XÓA THẬT (mặc định chỉ xem trước)")
    args = ap.parse_args(argv)

    plan = plan_cleanup(args.root, args.include_bak, args.include_archives)
    mode = "XÓA THẬT" if args.apply else "XEM TRƯỚC (không xóa gì)"
    print(f"[cleanup] {mode} | thư mục: {plan.root}")
    for it in plan.items:
        rel = os.path.relpath(it.path, plan.root)
        print(f"  {'thư mục' if it.kind == 'dir' else 'tệp    '} {_mb(it.size):>10}  {rel}   <- {it.reason}")
    for note in plan.notes:
        print(f"  {note}")
    dirs = sum(1 for i in plan.items if i.kind == "dir")
    print(f"[cleanup] {len(plan.items) - dirs} tệp + {dirs} thư mục, tổng {_mb(plan.total_bytes)}")

    if not args.apply:
        if plan.items:
            print("[cleanup] Chạy lại với --apply để xóa thật (nên dừng bot trước).")
        return 0
    done, errors = apply_plan(plan)
    print(f"[cleanup] Đã xóa {done} mục, {errors} lỗi.")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
