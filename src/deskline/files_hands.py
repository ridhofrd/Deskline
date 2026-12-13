"""File tools on the hands' side: shared folders, the phone transfer folders and a trash.

Every path the brain sends is "share/sub/path". It is resolved inside that share's folder,
symlinks included, and refused if it would land anywhere else. Read-only shares refuse
every change. Deleting moves to a trash folder instead.

In deployment the hands run as their own user, so the operating system enforces the same
limits (only the shared folders are mounted for that user); these checks are the second
line of defence and what makes development safe too.
"""

from __future__ import annotations

import base64
import contextlib
import io
import os
import re
import secrets
import shutil
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError

TO_PHONE = "to-phone"
FROM_PHONE = "from-phone"
TRANSFER = (TO_PHONE, FROM_PHONE)
SHARE_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
MAX_LIST = 500
MAX_TEXT_CHARS = 30_000
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_PDF_PAGES = 60
MAX_CHUNK = 1024 * 1024
TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".json",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".xml",
    ".html",
    ".htm",
    ".py",
    ".js",
    ".ts",
    ".css",
    ".sh",
    ".c",
    ".h",
    ".cpp",
    ".rs",
    ".go",
}


class FileError(Exception):
    """Something the brain asked for can't be done. The message is safe to show the model."""


@dataclass(frozen=True, slots=True)
class Share:
    name: str
    root: Path
    writable: bool


def parse_shares(spec: str) -> list[Share]:
    """Parse "Name=/path:rw;Other=/path:ro" (the SHARES setting)."""
    shares: list[Share] = []
    for item in filter(None, (p.strip() for p in spec.split(";"))):
        name, sep, rest = item.partition("=")
        path, _, mode = rest.rpartition(":")
        if not sep or not path or mode not in ("rw", "ro"):
            raise ValueError(f"bad share {item!r}: use Name=/absolute/path:rw (or :ro)")
        name = name.strip()
        if not SHARE_NAME.fullmatch(name) or name in TRANSFER:
            raise ValueError(f"bad share name {name!r}: letters, digits, - and _ only")
        if not Path(path).is_absolute():
            raise ValueError(f"share {name}: the path must be absolute")
        shares.append(Share(name, Path(path), mode == "rw"))
    return shares


def clean_name(name: str) -> str:
    """A safe file name from a phone upload: no folders, no hidden files, no odd characters."""
    name = unicodedata.normalize("NFC", name).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^\w .()+,=@-]", "_", name).strip(" .")
    return name[:120] or "upload"


class FileHands:
    def __init__(
        self,
        shares: list[Share],
        transfer_dir: Path,
        trash_dir: Path,
        *,
        upload_max_bytes: int = 100 * 1024 * 1024,
    ) -> None:
        self._shares: dict[str, Share] = {s.name: s for s in shares}
        for name in TRANSFER:
            self._shares[name] = Share(name, transfer_dir / name, True)
            with contextlib.suppress(OSError):  # created by the installer in deployment
                (transfer_dir / name).mkdir(parents=True, exist_ok=True)
        self._trash = trash_dir
        self._upload_max = upload_max_bytes
        self._uploads: dict[str, tuple[Path, Path, int]] = {}  # id -> (partial, final, size)

    # --- paths ---

    def _share(self, path: str) -> tuple[Share, str]:
        parts = [p for p in str(path).replace("\\", "/").split("/") if p not in ("", ".")]
        if not parts:
            raise FileError("give a path that starts with a shared folder's name")
        share = self._shares.get(parts[0])
        if share is None:
            raise FileError(f"no shared folder called {parts[0]!r}; known: {self._names()}")
        if ".." in parts:
            raise FileError("paths can't contain '..'")
        return share, "/".join(parts[1:])

    def _names(self) -> str:
        return ", ".join(self._shares)

    def resolve(self, path: str, *, write: bool = False) -> tuple[Share, Path]:
        share, rel = self._share(path)
        if write and not share.writable:
            raise FileError(f"{share.name} is read-only")
        root = share.root.resolve()
        target = (root / rel) if rel else root
        # Resolve symlinks in every existing part, then insist the result stays inside.
        real = target.resolve()
        if real != root and root not in real.parents:
            raise FileError("that path leads outside the shared folder")
        return share, real

    def _display(self, share: Share, path: Path) -> str:
        rel = path.relative_to(share.root.resolve()).as_posix()
        return share.name if rel == "." else f"{share.name}/{rel}"

    # --- operations (blocking; the caller runs them in a thread) ---

    def shares(self) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "writable": s.writable,
                "kind": "transfer" if s.name in TRANSFER else "share",
                "exists": s.root.is_dir(),
            }
            for s in self._shares.values()
        ]

    def list(self, path: str) -> dict[str, Any]:
        share, folder = self.resolve(path)
        if not folder.is_dir():
            raise FileError(f"{path} is not a folder")
        entries: list[dict[str, Any]] = []
        for item in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(entries) >= MAX_LIST:
                break
            with contextlib.suppress(OSError):
                info = item.stat()
                entries.append(
                    {
                        "name": item.name,
                        "type": "folder" if item.is_dir() else "file",
                        "size": 0 if item.is_dir() else info.st_size,
                        "modified": int(info.st_mtime),
                    }
                )
        return {"path": self._display(share, folder), "entries": entries}

    def read(self, path: str) -> dict[str, Any]:
        _share, file = self.resolve(path)
        if not file.is_file():
            raise FileError(f"{path} is not a file")
        if file.suffix.lower() == ".pdf":
            return {"kind": "pdf", **self._pdf_text(file)}
        if file.suffix.lower() not in TEXT_SUFFIXES and _looks_binary(file):
            raise FileError(f"{file.name} isn't a text or PDF file, so it can't be read")
        with file.open("rb") as handle:
            data = handle.read(MAX_READ_BYTES)
        text = data.decode("utf-8", errors="replace")
        return {
            "kind": "text",
            "text": text[:MAX_TEXT_CHARS],
            "truncated": len(text) > MAX_TEXT_CHARS or file.stat().st_size > MAX_READ_BYTES,
        }

    def _pdf_text(self, file: Path) -> dict[str, Any]:
        try:
            reader = PdfReader(file)
            pages = reader.pages[:MAX_PDF_PAGES]
            text = "\n".join((page.extract_text() or "") for page in pages)
        except (PdfReadError, ValueError, KeyError, TypeError) as exc:
            raise FileError(f"couldn't read {file.name} as a PDF ({type(exc).__name__})") from exc
        truncated = len(text) > MAX_TEXT_CHARS or len(reader.pages) > MAX_PDF_PAGES
        return {"text": text[:MAX_TEXT_CHARS], "truncated": truncated, "pages": len(reader.pages)}

    def search(self, path: str, query: str) -> dict[str, Any]:
        share, folder = self.resolve(path)
        needle = query.strip().lower()
        if not needle:
            raise FileError("the search is empty")
        hits: list[str] = []
        for current, dirs, files in os.walk(folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted([*dirs, *files]):
                if needle in name.lower():
                    hits.append(self._display(share, Path(current) / name))
                if len(hits) >= 100:
                    return {"matches": hits, "truncated": True}
        return {"matches": hits, "truncated": False}

    def mkdir(self, path: str) -> dict[str, Any]:
        share, folder = self.resolve(path, write=True)
        if folder.exists():
            raise FileError(f"{path} already exists")
        folder.mkdir(parents=True)
        return {"path": self._display(share, folder)}

    def move(self, src: str, dst: str, *, copy: bool = False) -> dict[str, Any]:
        src_share, source = self.resolve(src, write=not copy)
        dst_share, target = self.resolve(dst, write=True)
        if not source.exists():
            raise FileError(f"{src} doesn't exist")
        if source == src_share.root.resolve():
            raise FileError("a whole shared folder can't be moved or copied")
        if target.is_dir():
            target = target / source.name
        if target.exists():
            raise FileError(f"{self._display(dst_share, target)} already exists")
        if not target.parent.is_dir():
            raise FileError("the destination folder doesn't exist")
        if copy:
            if source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copy2(source, target)
        else:
            shutil.move(source, target)
        return {"path": self._display(dst_share, target)}

    def write(self, path: str, text: str, *, overwrite: bool = False) -> dict[str, Any]:
        share, file = self.resolve(path, write=True)
        if file.is_dir():
            raise FileError(f"{path} is a folder")
        if not file.parent.is_dir():
            raise FileError("the folder doesn't exist; make it first")
        replaced = file.exists()
        if replaced and not overwrite:
            raise FileError(f"{path} already exists; set overwrite to replace it")
        if replaced:
            self._to_trash(share, file, copy=True)  # the old version can be restored
        file.write_text(text, encoding="utf-8")
        return {"path": self._display(share, file), "replaced": replaced}

    def delete(self, path: str) -> dict[str, Any]:
        share, target = self.resolve(path, write=True)
        if not target.exists():
            raise FileError(f"{path} doesn't exist")
        if target == share.root.resolve():
            raise FileError("a whole shared folder can't be deleted")
        kept = self._to_trash(share, target)
        return {"path": self._display(share, target), "trash": kept.name}

    def _to_trash(self, share: Share, target: Path, *, copy: bool = False) -> Path:
        folder = self._trash / share.name
        folder.mkdir(parents=True, exist_ok=True)
        kept = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}-{target.name}"
        if copy:
            shutil.copy2(target, kept)
        else:
            shutil.move(target, kept)
        return kept

    def send_to_phone(self, path: str) -> dict[str, Any]:
        _share, source = self.resolve(path)
        if not source.is_file():
            raise FileError(f"{path} is not a file (send files one at a time)")
        outbox = self._shares[TO_PHONE]
        outbox.root.mkdir(parents=True, exist_ok=True)
        target = _free_name(outbox.root / source.name)
        shutil.copy2(source, target)
        return {"path": f"{TO_PHONE}/{target.name}", "name": target.name}

    # --- for the dashboard: download and upload in chunks ---

    def read_chunk(self, path: str, offset: int, size: int) -> dict[str, Any]:
        _share, file = self.resolve(path)
        if not file.is_file():
            raise FileError(f"{path} is not a file")
        size = max(1, min(int(size), MAX_CHUNK))
        with file.open("rb") as handle:
            handle.seek(max(0, int(offset)))
            data = handle.read(size)
        total = file.stat().st_size
        return {
            "data": base64.b64encode(data).decode(),
            "total": total,
            "eof": int(offset) + len(data) >= total,
            "name": file.name,
        }

    def upload_begin(self, name: str) -> dict[str, Any]:
        inbox = self._shares[FROM_PHONE].root
        inbox.mkdir(parents=True, exist_ok=True)
        upload_id = secrets.token_hex(8)
        final = _free_name(inbox / clean_name(name))
        partial = inbox / f".partial-{upload_id}"
        partial.touch(exist_ok=False)
        self._uploads[upload_id] = (partial, final, 0)
        return {"upload_id": upload_id}

    def upload_chunk(self, upload_id: str, data: str) -> dict[str, Any]:
        partial, final, size = self._upload(upload_id)
        chunk = base64.b64decode(data, validate=True)
        if len(chunk) > MAX_CHUNK:
            raise FileError("chunk too large")
        size += len(chunk)
        if size > self._upload_max:
            self.upload_abort(upload_id)
            raise FileError("the file is larger than the upload limit")
        with partial.open("ab") as handle:
            handle.write(chunk)
        self._uploads[upload_id] = (partial, final, size)
        return {"size": size}

    def upload_end(self, upload_id: str) -> dict[str, Any]:
        partial, final, size = self._upload(upload_id)
        final = _free_name(final)
        partial.rename(final)
        del self._uploads[upload_id]
        return {"path": f"{FROM_PHONE}/{final.name}", "size": size}

    def upload_abort(self, upload_id: str) -> dict[str, Any]:
        entry = self._uploads.pop(upload_id, None)
        if entry is not None:
            entry[0].unlink(missing_ok=True)
        return {}

    def _upload(self, upload_id: str) -> tuple[Path, Path, int]:
        entry = self._uploads.get(str(upload_id))
        if entry is None:
            raise FileError("unknown upload")
        return entry

    # --- dispatch ---

    def call(self, op: str, args: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        """Run one operation by name, e.g. call("list", {"path": "SandboxTest"})."""
        try:
            match op:
                case "shares":
                    return self.shares()
                case "list":
                    return self.list(str(args.get("path", "")))
                case "read":
                    return self.read(str(args.get("path", "")))
                case "search":
                    return self.search(str(args.get("path", "")), str(args.get("query", "")))
                case "mkdir":
                    return self.mkdir(str(args.get("path", "")))
                case "move" | "copy":
                    src, dst = str(args.get("src", "")), str(args.get("dst", ""))
                    return self.move(src, dst, copy=op == "copy")
                case "write":
                    path, text = str(args.get("path", "")), str(args.get("text", ""))
                    return self.write(path, text, overwrite=bool(args.get("overwrite")))
                case "delete":
                    return self.delete(str(args.get("path", "")))
                case "send_to_phone":
                    return self.send_to_phone(str(args.get("path", "")))
                case "read_chunk":
                    path = str(args.get("path", ""))
                    return self.read_chunk(
                        path, int(args.get("offset", 0)), int(args.get("size", MAX_CHUNK))
                    )
                case "upload_begin":
                    return self.upload_begin(str(args.get("name", "")))
                case "upload_chunk":
                    return self.upload_chunk(
                        str(args.get("upload_id", "")), str(args.get("data", ""))
                    )
                case "upload_end":
                    return self.upload_end(str(args.get("upload_id", "")))
                case "upload_abort":
                    return self.upload_abort(str(args.get("upload_id", "")))
                case _:
                    raise FileError(f"unknown file operation {op}")
        except FileNotFoundError as exc:
            raise FileError(f"not found: {Path(str(exc.filename or '')).name}") from exc
        except PermissionError as exc:
            raise FileError("permission denied") from exc
        except OSError as exc:
            raise FileError(f"couldn't do that ({exc.strerror or type(exc).__name__})") from exc


def _free_name(target: Path) -> Path:
    """target, or "name (2).ext", "name (3).ext"... if it's taken."""
    if not target.exists():
        return target
    for n in range(2, 1000):
        candidate = target.with_name(f"{target.stem} ({n}){target.suffix}")
        if not candidate.exists():
            return candidate
    raise FileError("too many files with that name")


def _looks_binary(file: Path) -> bool:
    with file.open("rb") as handle:
        head = handle.read(4096)
    return b"\0" in head or (bool(head) and _bad_utf8(head))


def _bad_utf8(head: bytes) -> bool:
    try:
        io.TextIOWrapper(io.BytesIO(head), encoding="utf-8", errors="strict").read()
    except UnicodeDecodeError as exc:
        return exc.start < len(head) - 4  # a cut-off character at the end is fine
    return False
