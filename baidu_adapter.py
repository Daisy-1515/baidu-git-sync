"""External MCP client. No uploader implementation or user credentials are bundled."""
import asyncio
import hashlib
import json
import os
import sys
from urllib.parse import urlsplit

import requests


def baidu_token(_):
    value = os.getenv("BAIDU_NETDISK_ACCESS_TOKEN", "").strip()
    if not value:
        raise RuntimeError("Set BAIDU_NETDISK_ACCESS_TOKEN before online operations")
    return value


async def connect(stack, root, mode, *, quiet_requests=False):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    if mode != "upload" or root is None or not root.is_file():
        raise RuntimeError("Specify a trusted fileupload_tool.py for loose-file uploads")
    path = root.resolve()
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-X", "utf8", str(path)], cwd=str(path.parent),
        env={"BAIDU_NETDISK_ACCESS_TOKEN": baidu_token(root), "PYTHONUTF8": "1"})
    # Upstream stderr can contain request URLs.
    err = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
    read, write = await stack.enter_async_context(stdio_client(params, errlog=err))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def call(session, tool, arguments, timeout=30):
    async with asyncio.timeout(timeout):
        result = await session.call_tool(tool, arguments)
    try:
        obj = result.structuredContent or json.loads(result.content[0].text)
    except (IndexError, AttributeError, ValueError):
        raise RuntimeError("Invalid MCP response") from None
    if result.isError or not isinstance(obj, dict):
        raise RuntimeError("MCP upload failed")
    return obj["result"] if isinstance(obj.get("result"), dict) else obj


def check_quota(token, needed):
    try:
        info = requests.get("https://pan.baidu.com/api/quota", timeout=20, allow_redirects=False,
                            params=dict(access_token=token, checkfree=1, checkexpire=1)).json()
        if info.get("errno") != 0 or type(info.get("free")) is not int or info["free"] < needed:
            raise ValueError
    except (requests.RequestException, ValueError, AttributeError):
        raise RuntimeError("Could not check Baidu Netdisk capacity") from None


def digests(path):
    with path.open("rb") as f:
        return (hashlib.file_digest(f, "sha256").hexdigest(),)


def download_digest(token, fs_id, byte_count):
    """Read a managed object by ID. Never forward exceptions containing request URLs."""
    try:
        request = dict(method="filemetas", access_token=token, fsids=json.dumps([int(fs_id)]), dlink=1)
        info = requests.get("https://pan.baidu.com/rest/2.0/xpan/multimedia",
                            params=request, timeout=20, allow_redirects=False).json()
        row = info["list"][0]
        if info.get("errno") != 0 or str(row["fs_id"]) != str(fs_id):
            raise ValueError
        link = row["dlink"]
        split = urlsplit(link)
        if split.scheme != "https" or not (split.hostname or "").endswith((".baidu.com", ".baidupcs.com")):
            raise ValueError
        digest = hashlib.sha256()
        received = 0
        with requests.get(link, params={"access_token": token}, headers={"User-Agent": "pan.baidu.com"},
                          stream=True, timeout=45) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1024 * 1024):
                received += len(chunk)
                if received > byte_count:
                    raise ValueError
                digest.update(chunk)
        if received != byte_count:
            raise ValueError
        return digest.hexdigest()
    except (requests.RequestException, ValueError, IndexError, KeyError, TypeError, AttributeError):
        raise RuntimeError("Read-back failed") from None
