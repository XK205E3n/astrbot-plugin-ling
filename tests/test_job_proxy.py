"""任务沙箱出网代理的离线测试：源站在本机回环上，把「是不是公网」的判断换成替身，不联网。"""
import asyncio
import base64
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("job_proxy", Path(__file__).resolve().parents[1] / "ops/sandbox/job_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

TOKEN = "a" * 32
JOB = "b" * 32


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "tokens").mkdir()
        (root / "net").mkdir()
        self.token_file = root / "tokens" / f"{JOB}.json"
        self.token_file.write_text(json.dumps({"token": TOKEN, "started": time.time()}))
        self.net = root / "net"
        for name, value in (("TOKENS", root / "tokens"), ("NET", self.net), ("JOBS", {}), ("ACTIVE", {})):
            p = patch.object(proxy, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.limit = asyncio.Semaphore(proxy.MAX_CONNECTIONS)
        self.front = await asyncio.start_server(lambda r, w: proxy.handle(r, w, self.limit), "127.0.0.1", 0, limit=proxy.HEAD_LIMIT)
        self.port = self.front.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.close, self.front)
        self.received = []
        self.origin = await asyncio.start_server(self.answer, "127.0.0.1", 0)
        self.origin_port = self.origin.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.close, self.origin)
        real_open = asyncio.open_connection
        for name, value in (("public_address", self.resolve), ("target_of", self.any_port(proxy.target_of))):
            p = patch.object(proxy, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.real_open = real_open

    async def close(self, server):
        server.close()

    async def answer(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        self.received.append(head.decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        await writer.drain()
        writer.close()

    async def resolve(self, host, port):
        if host == "blocked.test":
            raise proxy.Refused(403, "only public addresses are allowed")
        return "127.0.0.1"

    def any_port(self, real):
        def run(method, target):
            host, port, split = real(method, target)
            return host, self.origin_port, split
        return run

    def auth(self, token=TOKEN):
        return "Proxy-Authorization: Basic " + base64.b64encode(f"job:{token}".encode()).decode() + "\r\n"

    async def ask(self, head):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(head.encode())
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        return data.decode()

    def get(self, host="site.test", token=TOKEN):
        return f"GET http://{host}/a?b=1 HTTP/1.1\r\nHost: wrong\r\nProxy-Connection: keep-alive\r\n{self.auth(token)}\r\n"

    async def test_forwards_http_and_strips_proxy_headers_and_counts(self):
        answer = await self.ask(self.get())
        self.assertTrue(answer.startswith("HTTP/1.1 200"), answer)
        self.assertTrue(answer.endswith("hello"))
        sent = self.received[0]
        self.assertTrue(sent.startswith("GET /a?b=1 HTTP/1.1\r\nHost: site.test"), sent)
        self.assertNotIn("proxy-", sent.lower())
        saved = json.loads((self.net / f"{JOB}.json").read_text())
        self.assertEqual((saved["requests"], saved["sites"]), (1, {"site.test": 1}))
        self.assertGreater(saved["down"], 5)
        entry = json.loads((self.net / f"{JOB}.jsonl").read_text().splitlines()[0])
        self.assertEqual((entry["host"], entry["result"]), ("site.test", "ok"))

    async def test_connect_tunnels_bytes(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"CONNECT site.test:443 HTTP/1.1\r\n{self.auth()}\r\n".encode())
        await writer.drain()
        self.assertIn(b"200", await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5))
        writer.write(b"GET / HTTP/1.1\r\n\r\n")
        await writer.drain()
        self.assertIn(b"hello", await asyncio.wait_for(reader.read(), 5))
        writer.close()

    async def test_needs_a_live_token(self):
        self.assertIn("407", (await self.ask(self.get(token="c" * 32))).splitlines()[0])
        self.assertIn("407", (await self.ask("GET http://site.test/ HTTP/1.1\r\n\r\n")).splitlines()[0])
        self.token_file.write_text(json.dumps({"token": TOKEN, "started": time.time() - proxy.JOB_SECONDS - 1}))
        self.assertIn("407", (await self.ask(self.get())).splitlines()[0])

    async def test_private_targets_are_refused_and_counted(self):
        self.assertIn("403", (await self.ask(self.get("blocked.test"))).splitlines()[0])
        self.assertEqual(json.loads((self.net / f"{JOB}.json").read_text())["blocked"], 1)
        self.assertEqual(self.received, [])

    async def test_budgets(self):
        with patch.object(proxy, "MAX_REQUESTS", 1):
            await self.ask(self.get())
            self.assertIn("429", (await self.ask(self.get("other.test"))).splitlines()[0])
        with patch.object(proxy, "MAX_DOWN", 1):
            job = proxy.JOBS[JOB]
            job.requests = 0
            answer = await self.ask(self.get("third.test"))
            self.assertNotIn("hello", answer)

    async def test_site_rate_waits_then_refuses(self):
        job = proxy.Job(JOB, time.time())
        with patch.object(proxy.asyncio, "sleep") as slept:
            slept.return_value = None
            for _ in range(3):
                await job.wait_turn("a.test")
            self.assertEqual(slept.await_args.args[0], 0.0)
            await job.wait_turn("a.test")
            self.assertGreater(slept.await_args.args[0], 0.5)
        with patch.object(proxy, "MAX_SITE_WAIT", 0.5), patch.object(proxy.asyncio, "sleep"):
            with self.assertRaises(proxy.Refused):
                for _ in range(5):
                    await job.wait_turn("a.test")


class AddressTests(unittest.TestCase):
    def test_only_global_addresses(self):
        for bad in ("127.0.0.1", "10.0.0.7", "172.30.0.1", "169.254.169.254", "100.64.0.1", "192.168.1.1", "::1", "::ffff:10.0.0.1", "fe80::1", "224.0.0.1"):
            self.assertFalse(proxy.allowed(bad), bad)
        self.assertTrue(proxy.allowed("1.1.1.1"))
        with patch.object(proxy, "OWN_ADDRESSES", {"1.1.1.1"}):
            self.assertFalse(proxy.allowed("1.1.1.1"))

    def test_ports_and_schemes(self):
        self.assertEqual(proxy.target_of("CONNECT", "a.test:443")[:2], ("a.test", 443))
        self.assertEqual(proxy.target_of("GET", "http://a.test/x")[:2], ("a.test", 80))
        for method, target in (("CONNECT", "a.test:22"), ("GET", "http://a.test:8080/"), ("GET", "ftp://a.test/"), ("GET", "/relative")):
            with self.assertRaises(proxy.Refused):
                proxy.target_of(method, target)


if __name__ == "__main__":
    unittest.main()
