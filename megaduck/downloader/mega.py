"""Mega.nz protocol client.

Implements enough of the Mega cloud-drive API to fetch:

* Public **file** links — ``mega.nz/file/ID#KEY`` and legacy ``#!ID!KEY``.
* Public **folder** links — ``mega.nz/folder/ID#KEY`` and the
  single-file-in-folder form ``mega.nz/folder/ID#KEY/file/NODEHANDLE``.

Public-folder support requires walking the node tree returned by the ``f``
command and decrypting per-node keys: every node's ``k`` field is
``shareHandle:base64(parent_key.encrypt(node_key))`` so we decrypt children
in tree order, seeding the map with the URL's master key under the share's
(== root folder's) handle.

This module is purely transport + crypto; the chunked download is driven by
:mod:`megaduck.downloader.runner`. MAC computation for integrity verification
lives at :func:`compute_file_mac` and is invoked once a file finishes.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import struct
from dataclasses import dataclass
from pathlib import Path

import httpx
from Crypto.Cipher import AES

log = logging.getLogger(__name__)

API_URL = "https://g.api.mega.co.nz/cs"


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------

def _b64_to_bytes(s: str) -> bytes:
    s = s.replace("-", "+").replace("_", "/").replace(",", "")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


def _bytes_to_b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _a32_from_bytes(b: bytes) -> list[int]:
    if len(b) % 4:
        b = b + b"\x00" * (4 - len(b) % 4)
    return list(struct.unpack(f">{len(b)//4}I", b))


def _bytes_from_a32(a: list[int]) -> bytes:
    return struct.pack(f">{len(a)}I", *a)


def _xor_a32(a: list[int], b: list[int]) -> list[int]:
    return [x ^ y for x, y in zip(a, b)]


def _xor16(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

URL_NEW = re.compile(
    r"mega\.nz/(file|folder)/([A-Za-z0-9_-]+)#([A-Za-z0-9_,\-]+)(?:/file/([A-Za-z0-9_-]+))?"
)
URL_OLD = re.compile(r"mega\.(?:nz|co\.nz)/#!([A-Za-z0-9_-]+)!([A-Za-z0-9_,\-]+)")


@dataclass
class ParsedUrl:
    kind: str  # 'file' | 'folder' | 'folder_file'
    primary_id: str
    key_b64: str
    node_handle: str | None = None


def parse_url(url: str) -> ParsedUrl:
    m = URL_NEW.search(url)
    if m:
        kind_word, primary, key, node = m.group(1), m.group(2), m.group(3), m.group(4)
        if kind_word == "file":
            return ParsedUrl("file", primary, key)
        if node:
            return ParsedUrl("folder_file", primary, key, node)
        return ParsedUrl("folder", primary, key)
    m = URL_OLD.search(url)
    if m:
        return ParsedUrl("file", m.group(1), m.group(2))
    raise ValueError(f"Not a recognized Mega URL: {url!r}")


# ---------------------------------------------------------------------------
# Key + attribute crypto
# ---------------------------------------------------------------------------

def _decode_file_key_raw(raw: bytes) -> tuple[bytes, bytes, tuple[int, int]]:
    """Split a 32-byte Mega file key into (aes_key, iv8, meta_mac)."""
    if len(raw) < 32:
        raise ValueError("Mega file key must be ≥32 bytes")
    k = _a32_from_bytes(raw[:32])
    aes = _xor_a32(k[0:4], k[4:8])
    iv = k[4:6] + [0, 0]
    meta_mac = (k[6], k[7])
    return _bytes_from_a32(aes), _bytes_from_a32(iv)[:8], meta_mac


def decode_file_key(key_b64: str) -> tuple[bytes, bytes, tuple[int, int]]:
    return _decode_file_key_raw(_b64_to_bytes(key_b64))


def _decrypt_attr(attr_b64: str, aes_key: bytes) -> dict:
    blob = _b64_to_bytes(attr_b64)
    if len(blob) % 16:
        blob += b"\x00" * (16 - len(blob) % 16)
    plain = AES.new(aes_key, AES.MODE_CBC, b"\x00" * 16).decrypt(blob)
    if not plain.startswith(b"MEGA{"):
        raise ValueError("Attribute decryption failed (bad key?)")
    text = plain[4:].rstrip(b"\x00").decode("utf-8", errors="replace")
    end = text.rfind("}")
    if end >= 0:
        text = text[: end + 1]
    return json.loads(text)


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

# Mega API integer error codes that should be retried with backoff.
# -3 EAGAIN, -4 ERATELIMIT, -6 ETOOMANY. The Mega web client retries these.
_RETRYABLE_API_ERRORS = frozenset({-3, -4, -6})
_MAX_API_RETRIES = 6


async def _api_call(payload: list, *, n: str | None = None, client: httpx.AsyncClient | None = None):
    owns = client is None
    if owns:
        client = httpx.AsyncClient(timeout=30.0)
    try:
        params: dict[str, str] = {"id": "0"}
        if n:
            params["n"] = n

        last_err: int | None = None
        for attempt in range(_MAX_API_RETRIES):
            resp = await client.post(API_URL, params=params, json=payload)
            resp.raise_for_status()
            data = resp.json()
            err: int | None = None
            if isinstance(data, int):
                err = data
            elif isinstance(data, list) and data and isinstance(data[0], int):
                err = data[0]
            if err is None:
                return data
            if err not in _RETRYABLE_API_ERRORS:
                raise RuntimeError(f"Mega API error {err}")
            last_err = err
            # Exponential backoff with jitter: 0.5, 1, 2, 4, 8, 16 seconds (capped)
            delay = min(0.5 * (2 ** attempt), 16.0) + random.uniform(0, 0.5)
            log.info("Mega API error %d (attempt %d/%d); retrying in %.1fs",
                     err, attempt + 1, _MAX_API_RETRIES, delay)
            await asyncio.sleep(delay)
        raise RuntimeError(f"Mega API error {last_err} after {_MAX_API_RETRIES} retries")
    finally:
        if owns:
            await client.aclose()


# ---------------------------------------------------------------------------
# MegaFile / fetch
# ---------------------------------------------------------------------------

@dataclass
class MegaFile:
    file_id: str
    raw_key_b64: str
    name: str
    size: int
    url: str
    aes_key: bytes
    iv8: bytes
    meta_mac: tuple[int, int]


@dataclass
class FolderEntry:
    handle: str
    name: str
    size: int
    parent: str
    key_raw: bytes  # 32 bytes (file key blob)


async def fetch_file_link(url: str, *, client: httpx.AsyncClient | None = None) -> MegaFile:
    p = parse_url(url)
    if p.kind != "file":
        raise ValueError("fetch_file_link only handles plain file URLs")
    aes_key, iv8, meta_mac = decode_file_key(p.key_b64)
    data = await _api_call([{"a": "g", "g": 1, "p": p.primary_id}], client=client)
    entry = data[0]
    if "g" not in entry:
        raise RuntimeError(f"Mega response missing download URL: {entry!r}")
    attrs = _decrypt_attr(entry["at"], aes_key)
    return MegaFile(
        file_id=p.primary_id,
        raw_key_b64=p.key_b64,
        name=attrs.get("n", p.primary_id),
        size=int(entry["s"]),
        url=entry["g"],
        aes_key=aes_key,
        iv8=iv8,
        meta_mac=meta_mac,
    )


async def fetch_folder(url: str, *, client: httpx.AsyncClient | None = None) -> list[FolderEntry]:
    """Enumerate files in a public folder share. Subfolders are recursed."""
    p = parse_url(url)
    if p.kind not in ("folder", "folder_file"):
        raise ValueError("fetch_folder requires a folder URL")
    master_raw = _b64_to_bytes(p.key_b64)
    if len(master_raw) != 16:
        raise ValueError(f"Folder master key must be 16 bytes, got {len(master_raw)}")

    data = await _api_call(
        [{"a": "f", "c": 1, "r": 1, "ca": 1}], n=p.primary_id, client=client
    )
    nodes = data[0].get("f", [])
    log.info(
        "fetch_folder %s: api returned %d nodes (keys=%s)",
        p.primary_id, len(nodes), list(data[0].keys()),
    )

    # Seed master key against the share-root node's handle. Mega's URL folder
    # id is *not* the same as the share-root node handle that children's `k`
    # fields reference. The share root is the node whose `k` entry prefix
    # equals its own handle (self-referenced); for public folder shares Mega
    # serves it as t=1 (not t=2). Fall back to counting prefix frequency.
    folder_keys: dict[str, bytes] = {}
    prefix_counts: dict[str, int] = {}
    for node in nodes:
        h = node.get("h")
        k_field = node.get("k", "")
        for entry in k_field.split("/"):
            if ":" not in entry:
                continue
            prefix = entry.split(":", 1)[0]
            prefix_counts[prefix] = prefix_counts.get(prefix, 0) + 1
            if prefix == h:
                folder_keys[h] = master_raw
    # Also pick up any t=2 share root if Mega ever sends one.
    for node in nodes:
        if int(node.get("t", -1)) == 2:
            folder_keys[node["h"]] = master_raw
    # Last-resort fallback: seed against the most-referenced prefix handle
    # (likely the share root) and the URL id.
    if not folder_keys and prefix_counts:
        top = max(prefix_counts, key=prefix_counts.get)
        folder_keys[top] = master_raw
    folder_keys.setdefault(p.primary_id, master_raw)
    files: list[FolderEntry] = []
    decrypt_failures: list[tuple[str, str]] = []

    # Iterate until no new nodes can be decrypted (handles arbitrary parent order)
    pending = list(nodes)
    progress = True
    while pending and progress:
        progress = False
        next_round: list[dict] = []
        for node in pending:
            t = int(node.get("t", -1))
            if t not in (0, 1):
                continue  # share-root (t=2) etc.
            h = node["h"]
            k_field = node.get("k", "")
            node_key: bytes | None = None
            tried: list[str] = []
            for entry in k_field.split("/"):
                if ":" not in entry:
                    continue
                handle, enc_b64 = entry.split(":", 1)
                tried.append(handle)
                parent_key = folder_keys.get(handle)
                if parent_key is None:
                    continue
                try:
                    enc = _b64_to_bytes(enc_b64)
                    if len(enc) % 16:
                        continue
                    node_key = AES.new(parent_key, AES.MODE_ECB).decrypt(enc)
                except Exception:  # noqa: BLE001
                    continue
                break
            if node_key is None:
                next_round.append(node)
                decrypt_failures.append((h, ",".join(tried) or "<no-k-field>"))
                continue
            progress = True
            if t == 1:  # folder
                # Don't overwrite a key that's already seeded — most importantly
                # the share-root entry, whose URL master key is what decrypts
                # *children's* k entries in a public-folder share. The root's
                # own self-k entry can decrypt to a different value (some
                # shares use a separate "ownership" key for the root that is
                # not the children's parent key); blindly overwriting breaks
                # every child.
                folder_keys.setdefault(h, node_key[:16])
            else:  # file
                if len(node_key) < 32:
                    log.warning("file %s: node_key too short (%d bytes)", h, len(node_key))
                    continue
                aes_key, _iv8, _mac = _decode_file_key_raw(node_key[:32])
                # Require attribute decryption to succeed. If it doesn't, the
                # parent key we picked decoded a garbage node_key (Mega's k
                # field can list multiple prefix:enc pairs and we picked the
                # wrong one). Drop the entry rather than queueing a download
                # with a bad key.
                try:
                    attrs = _decrypt_attr(node.get("a", ""), aes_key)
                except Exception as e:  # noqa: BLE001
                    log.warning("folder %s: skipping file %s — attr decrypt failed (%s); "
                                "k_field tried prefixes=%s",
                                p.primary_id, h, e, tried)
                    continue
                progress = True  # ensure outer loop sees forward progress
                files.append(FolderEntry(
                    handle=h,
                    name=attrs.get("n", h),
                    size=int(node.get("s", 0)),
                    parent=node.get("p", ""),
                    key_raw=node_key[:32],
                ))
        pending = next_round
    if pending:
        log.warning(
            "fetch_folder %s: %d node(s) unresolved. Known parent keys: %s. Failures: %s",
            p.primary_id, len(pending), list(folder_keys.keys()),
            decrypt_failures[:5],
        )
    log.info("fetch_folder %s: %d files extracted", p.primary_id, len(files))
    return files


async def fetch_folder_raw(url: str, *, client: httpx.AsyncClient | None = None) -> dict:
    """Return the raw Mega API response for a folder URL — for debugging."""
    p = parse_url(url)
    if p.kind not in ("folder", "folder_file"):
        raise ValueError("fetch_folder_raw requires a folder URL")
    master_raw = _b64_to_bytes(p.key_b64)
    data = await _api_call(
        [{"a": "f", "c": 1, "r": 1, "ca": 1}], n=p.primary_id, client=client
    )
    return {
        "folder_id": p.primary_id,
        "master_key_len": len(master_raw),
        "response": data,
    }



async def fetch_folder_file(
    folder_id: str,
    node_handle: str,
    file_key_raw: bytes,
    *,
    client: httpx.AsyncClient | None = None,
) -> MegaFile:
    aes_key, iv8, meta_mac = _decode_file_key_raw(file_key_raw)
    data = await _api_call(
        [{"a": "g", "g": 1, "n": node_handle}], n=folder_id, client=client
    )
    entry = data[0]
    if "g" not in entry:
        raise RuntimeError(f"Mega response missing download URL: {entry!r}")
    attrs = _decrypt_attr(entry["at"], aes_key)
    return MegaFile(
        file_id=node_handle,
        raw_key_b64=_bytes_to_b64(file_key_raw),
        name=attrs.get("n", node_handle),
        size=int(entry["s"]),
        url=entry["g"],
        aes_key=aes_key,
        iv8=iv8,
        meta_mac=meta_mac,
    )


async def fetch_file(url: str, *, client: httpx.AsyncClient | None = None) -> MegaFile:
    """Resolve any single-file Mega URL (plain file or folder/file) to a MegaFile."""
    p = parse_url(url)
    if p.kind == "file":
        return await fetch_file_link(url, client=client)
    if p.kind == "folder_file":
        entries = await fetch_folder(url, client=client)
        assert p.node_handle is not None
        for e in entries:
            if e.handle == p.node_handle:
                return await fetch_folder_file(
                    p.primary_id, p.node_handle, e.key_raw, client=client
                )
        raise RuntimeError(f"Node {p.node_handle} not found in folder {p.primary_id}")
    raise ValueError("fetch_file: folder URL must be expanded with fetch_folder")


def folder_file_url(folder_id: str, key_b64: str, node_handle: str) -> str:
    return f"https://mega.nz/folder/{folder_id}#{key_b64}/file/{node_handle}"


# ---------------------------------------------------------------------------
# Integrity: Mega chunk-MAC verification
# ---------------------------------------------------------------------------
#
# Mega divides each file into MAC-chunks whose sizes follow the sequence
# 128, 256, 384, 512, 640, 768, 896, 1024 KiB and then stay at 1024 KiB. For
# each MAC chunk:
#
#     chunk_mac = iv8 || iv8
#     for each 16-byte plaintext block b:
#         chunk_mac = AES_encrypt(aes_key, chunk_mac ⊕ b)
#
# That's exactly AES-CBC of the chunk with IV = iv8||iv8 — we use the
# C-accelerated CBC mode and take the last ciphertext block. The file-level
# MAC folds chunk MACs with:
#
#     file_mac = 0
#     file_mac = AES_encrypt(aes_key, file_mac ⊕ chunk_mac)
#
# Then it's compressed to 8 bytes (two u32) by XOR-ing the four word halves;
# that is what ``meta_mac`` from the file key encodes.

def compute_file_mac(
    path: str | Path,
    aes_key: bytes,
    iv8: bytes,
    progress: "callable | None" = None,
) -> tuple[int, int]:
    path = Path(path)
    iv_block = iv8 + iv8  # 16 bytes
    file_size = path.stat().st_size
    file_mac = b"\x00" * 16
    ecb = AES.new(aes_key, AES.MODE_ECB)
    mac_chunk_size = 128 * 1024
    pos = 0
    with open(path, "rb") as f:
        while pos < file_size:
            n = min(mac_chunk_size, file_size - pos)
            data = f.read(n)
            if len(data) != n:
                raise IOError(f"short read at {pos} ({len(data)}/{n})")
            if len(data) % 16:
                data = data + b"\x00" * (16 - len(data) % 16)
            cbc = AES.new(aes_key, AES.MODE_CBC, iv=iv_block)
            chunk_mac = cbc.encrypt(data)[-16:]
            file_mac = ecb.encrypt(_xor16(file_mac, chunk_mac))
            pos += n
            if mac_chunk_size < 1024 * 1024:
                mac_chunk_size += 128 * 1024
            if progress is not None:
                try:
                    progress(pos)
                except Exception:  # noqa: BLE001
                    pass
    m = struct.unpack(">4I", file_mac)
    return (m[0] ^ m[1], m[2] ^ m[3])
