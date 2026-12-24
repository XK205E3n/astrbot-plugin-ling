#!/usr/bin/python3 -I
"""任务沙箱的出网代理。任务容器的网络没有出路，只能连到这里。
只放行公网 80/443，按任务令牌计数限速，记下访问了哪些站。主人 11-07 批准的沙箱第二版第二期。"""
import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

LISTEN = ("172.30.0.1", 3128)
TOKENS = Path("/run/ling-sandbox/job-tokens")
NET = Path("/var/lib/ling-sandbox/net")
OWN_ADDRESSES = set(filter(None, os.environ.get("LING_OWN_ADDRESSES", "").split(",")))   # 服务器自己的公网地址算公网，要单独拦
JOB_SECONDS = 1500
MAX_REQUESTS = 300
MAX_DOWN = 500 * 1024 ** 2
MAX_UP = 5 * 1024 ** 2
SITE_RATE, SITE_BURST, MAX_SITE_WAIT = 1.0, 3.0, 20.0
MAX_CONNECTIONS = 20
HEAD_LIMIT = 16 * 1024
HEAD_SECONDS, CONNECT_SECONDS, IDLE_SECONDS = 15, 15, 60
KEEP_DAYS = 7


class Refused(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code, self.reason = code, reason


class Job:
    def __init__(self, ident, started):
        self.id, self.started = ident, started
        saved = json.loads(self.summary_path.read_text()) if self.summary_path.exists() else {}
        self.requests, self.down, self.up = saved.get("requests", 0), saved.get("down", 0), saved.get("up", 0)
        self.blocked, self.sites = saved.get("blocked", 0), saved.get("sites", {})
        self.buckets = {}

    @property
    def summary_path(self):
        return NET / f"{self.id}.json"

    def save(self):
        temp = self.summary_path.with_suffix(".tmp")
        temp.write_text(json.dumps({"requests": self.requests, "down": self.down, "up": self.up,
                                    "blocked": self.blocked, "sites": self.sites}))
        temp.replace(self.summary_path)

    def log(self, **entry):
        with open(NET / f"{self.id}.jsonl", "a") as out:
            out.write(json.dumps({"t": round(time.time(), 1), **entry}, ensure_ascii=False) + "\n")

    async def wait_turn(self, host):
        """同一个网站每秒最多 1 次，可以攒 3 次。超了就排一会儿，排太久才拒绝。"""
        now = time.monotonic()
        level, last = self.buckets.get(host, (SITE_BURST, now))
        level = min(SITE_BURST, level + (now - last) * SITE_RATE)
        wait = max(0.0, (1 - level) / SITE_RATE)
        if wait > MAX_SITE_WAIT:
            raise Refused(429, "too many requests to this site")
        self.buckets[host] = (level - 1, now)
        await asyncio.sleep(wait)


JOBS = {}
ACTIVE = {}


def live_token(job):
    return (TOKENS / f"{job.id}.json").exists() and time.time() < job.started + JOB_SECONDS


def authenticate(headers):
    kind, _, value = headers.get("proxy-authorization", "").partition(" ")
    try:
        user, _, secret = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        user, secret = "", ""
    if kind.lower() == "basic" and user == "job" and secret:
        for path in TOKENS.glob("*.json"):
            entry = json.loads(path.read_text())
            if hmac.compare_digest(entry["token"], secret):
                job = JOBS.setdefault(path.stem, Job(path.stem, entry["started"]))
                if live_token(job):
                    return job
    raise Refused(407, "proxy authentication required")


def allowed(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and str(ip) not in OWN_ADDRESSES


async def public_address(host, port):
    """自己解析域名，每个结果都要是公网，连接时直接用解析出的地址，防止解析两次被换成内网。"""
    try:
        rows = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise Refused(502, "cannot resolve host") from None
    addresses = [row[4][0] for row in rows]
    if not addresses or not all(allowed(a) for a in addresses):
        raise Refused(403, "only public addresses are allowed")
    return addresses[0]


def parse_head(raw):
    lines = raw.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or any(ord(c) < 33 for c in parts[1]):
        raise Refused(400, "bad request")
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return parts[0].upper(), parts[1], headers


def target_of(method, target):
    if method == "CONNECT":
        split = urlsplit("//" + target)
    else:
        split = urlsplit(target)
        if split.scheme != "http":
            raise Refused(400, "absolute http url required")
    try:
        port = split.port or 80
    except ValueError:
        raise Refused(400, "bad port") from None
    if not split.hostname or port not in (80, 443):
        raise Refused(403, "only ports 80 and 443 are allowed")
    return split.hostname.lower(), port, split


async def pump(reader, writer, job, field, limit):
    while data := await asyncio.wait_for(reader.read(65536), IDLE_SECONDS):
        setattr(job, field, getattr(job, field) + len(data))
        if getattr(job, field) > limit:
            raise Refused(413, f"{field} budget used up")
        writer.write(data)
        await writer.drain()


async def relay(client_reader, client_writer, server_reader, server_writer, job):
    tasks = [asyncio.ensure_future(pump(client_reader, server_writer, job, "up", MAX_UP)),
             asyncio.ensure_future(pump(server_reader, client_writer, job, "down", MAX_DOWN))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(reader, writer, limit):
    raw = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS))[:-4]
    method, target, headers = parse_head(raw)
    job = authenticate(headers)
    ACTIVE[asyncio.current_task()] = job
    host, port = "", 0
    began = time.time()
    up, down = job.up, job.down
    result = "ok"
    try:
        if job.requests >= MAX_REQUESTS:
            raise Refused(429, "request budget used up")
        host, port, split = target_of(method, target)
        job.requests += 1
        job.sites[host] = job.sites.get(host, 0) + 1
        await job.wait_turn(host)
        address = await public_address(host, port)
        try:
            await asyncio.wait_for(limit.acquire(), 5)
        except asyncio.TimeoutError:
            raise Refused(503, "too many connections") from None
        try:
            try:
                server_reader, server_writer = await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_SECONDS)
            except (OSError, asyncio.TimeoutError):
                raise Refused(502, "cannot connect") from None
            try:
                if method == "CONNECT":
                    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    await writer.drain()
                else:
                    path = (split.path or "/") + ("?" + split.query if split.query else "")
                    kept = [f"{k}: {v}" for k, v in headers.items() if not k.startswith("proxy-") and k not in ("connection", "host")]
                    server_writer.write("\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {split.netloc}", "Connection: close", *kept, "", ""]).encode("latin-1"))
                    await server_writer.drain()
                await relay(reader, writer, server_reader, server_writer, job)
            finally:
                server_writer.close()
        finally:
            limit.release()
    except Refused as refused:
        result = refused.reason
        job.blocked += 1
        raise
    except (asyncio.TimeoutError, OSError, asyncio.IncompleteReadError):
        result = "dropped"
    finally:
        job.log(host=host, port=port, method=method, up=job.up - up, down=job.down - down, seconds=round(time.time() - began, 1), result=result)
        job.save()
        ACTIVE.pop(asyncio.current_task(), None)


async def handle(reader, writer, limit):
    try:
        await serve(reader, writer, limit)
    except Refused as refused:
        extra = 'Proxy-Authenticate: Basic realm="job"\r\n' if refused.code == 407 else ""
        try:
            writer.write(f"HTTP/1.1 {refused.code} {refused.reason}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
        except OSError:
            pass
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, ValueError):
        pass
    finally:
        writer.close()


async def watchdog():
    """任务被停或到点，已经连着的也要断。"""
    while True:
        await asyncio.sleep(2)
        for task, job in list(ACTIVE.items()):
            if not live_token(job):
                task.cancel()


async def forget_old():
    while True:
        cutoff = time.time() - KEEP_DAYS * 86400
        for path in NET.iterdir():
            if path.stat().st_mtime < cutoff:
                JOBS.pop(path.stem, None)
                path.unlink(missing_ok=True)
        await asyncio.sleep(3600)


async def main():
    limit = asyncio.Semaphore(MAX_CONNECTIONS)
    server = await asyncio.start_server(lambda r, w: handle(r, w, limit), *LISTEN, limit=HEAD_LIMIT)
    await asyncio.gather(server.serve_forever(), watchdog(), forget_old())


if __name__ == "__main__":
    asyncio.run(main())
