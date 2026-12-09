"""overlay_bridge.py: the desktop overlay's endpoint, run against its mock backend (no Discord, no bot)."""
import base64, json, os, struct, sys, tempfile, time, unittest, urllib.error, urllib.request, zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import overlay_bridge as ob  # noqa: E402


def quad_png(w=120, h=80, alpha=False):
    cols = [(229, 57, 53), (67, 160, 71), (30, 136, 229), (253, 216, 53)]
    raw = bytearray()
    for y in range(h):
        raw.append(y % 5)  # every filter type, encoded below
        line = bytearray()
        for x in range(w):
            line += bytes(cols[(y >= h // 2) * 2 + (x >= w // 2)]) + (b"\xff" if alpha else b"")
        raw += line
    # apply the filters for real so the decoder has to undo them
    n = 4 if alpha else 3
    stride = w * n
    out, prev = bytearray(), bytearray(stride)
    for y in range(h):
        f = raw[y * (stride + 1)]
        cur = raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)]
        enc = bytearray()
        for i in range(stride):
            a = cur[i - n] if i >= n else 0
            b = prev[i]
            c = prev[i - n] if i >= n else 0
            p = a + b - c
            pr = a if abs(p - a) <= abs(p - b) and abs(p - a) <= abs(p - c) else b if abs(p - b) <= abs(p - c) else c
            enc.append((cur[i] - [0, a, b, (a + b) // 2, pr][f]) & 255)
        out += bytes([f]) + enc
        prev = cur

    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6 if alpha else 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(out))) + chunk(b"IEND", b""))


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.ep = os.path.join(cls.dir, "endpoint.json")
        os.environ["PROMINENCE_OVERLAY_ENDPOINT"] = cls.ep
        cls.backend = ob.MockBackend(log=os.path.join(cls.dir, "sent.jsonl"), delay=0.3)
        cls.srv = ob.serve(cls.backend, port=0, block=False)
        cls.info = json.load(open(cls.ep))

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        os.environ.pop("PROMINENCE_OVERLAY_ENDPOINT", None)

    def req(self, path, body=None, headers=None, host=None):
        h = {"Authorization": "Bearer " + self.info["token"]}
        h.update(headers or {})
        r = urllib.request.Request(f"http://127.0.0.1:{self.info['port']}{path}", headers=h,
                                   data=json.dumps(body).encode() if body is not None else None)
        if host:
            r.add_header("Host", host)
        with urllib.request.urlopen(r, timeout=10) as resp:
            data = resp.read()
            return json.loads(data) if resp.headers.get("Content-Type") == "application/json" else data

    def refused(self, **kw):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/ping", **kw)
        return e.exception.code

    def test_endpoint_file(self):
        self.assertEqual(self.info["port"], self.srv.server_address[1])
        self.assertGreater(len(self.info["token"]), 30)
        if os.name == "posix":
            self.assertEqual(os.stat(self.ep).st_mode & 0o777, 0o600)

    def test_auth(self):
        self.assertTrue(self.req("/ping")["ok"])
        self.assertEqual(self.refused(headers={"Authorization": "Bearer nope"}), 401)
        self.assertEqual(self.refused(headers={"Origin": "https://example.com"}), 401)
        self.assertEqual(self.refused(host="evil.example.com"), 401)

    def test_avatar(self):
        png = self.req("/avatar")
        self.assertEqual(ob.png_size(png), (128, 128))

    def test_png_decoder(self):
        for alpha in (False, True):
            self.assertEqual(ob.quarters(quad_png(alpha=alpha)), ["red", "green", "blue", "yellow"])

    def test_round_trip(self):
        png = base64.b64encode(quad_png()).decode()
        sent = self.req("/send", {"text": "what is this", "images": [png]})
        self.assertTrue(sent["id"] and sent["after"].isdigit())
        first = self.req(f"/status?id={sent['id']}&after={sent['after']}")
        self.assertFalse(first["done"])
        self.assertEqual(first["working"], "looking at it")
        time.sleep(0.9)
        st = self.req(f"/status?id={sent['id']}&after={sent['after']}")
        self.assertTrue(st["done"])
        self.assertIn("120x80, quarters red green blue yellow", st["messages"][0]["text"])
        rows = [json.loads(line) for line in open(self.backend.log)]
        got = next(r for r in rows if r.get("id") == sent["id"] and "text" in r)
        self.assertEqual(got["images"], ["120x80"])
        self.assertTrue(any(r.get("delivered") and r["id"] == sent["id"] for r in rows))

    def wait_done(self, sent):
        for _ in range(40):
            st = self.req(f"/status?id={sent['id']}&after={sent['after']}")
            if st["done"]:
                return st
            time.sleep(0.1)
        self.fail("never done")

    def test_discord_switch(self):
        ids = {}
        for name, body in (("missing", {}), ("off", {"discord": False}), ("on", {"discord": True})):
            sent = self.req("/send", dict(body, text=f"switch {name}"))
            ids[sent["id"]] = name == "on"
            st = self.wait_done(sent)
            self.assertIn(f"(discord {'on' if name == 'on' else 'off'})", st["messages"][0]["text"])
        rows = [json.loads(line) for line in open(self.backend.log)]
        got = {r["id"]: r["discord"] for r in rows if r.get("id") in ids and "text" in r}
        self.assertEqual(got, ids)

    def test_media(self):
        st = self.wait_done(self.req("/send", {"text": "show me /mockimage"}))
        url = st["messages"][0]["images"][0]
        self.assertTrue(url.startswith("/media?k="))
        self.assertEqual(ob.png_size(self.req(url)), (128, 128))
        for bad in ("/media?k=nope", "/media", "/media?k=../endpoint.json"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.req(bad)
            self.assertEqual(e.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req(url, headers={"Authorization": "Bearer nope"})
        self.assertEqual(e.exception.code, 401)

    def test_stop_and_errors(self):
        self.assertEqual(self.req("/send", {"text": "/stop"})["immediate"], "nothing running")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/send", {"text": ""})
        self.assertEqual(e.exception.code, 400)
        self.assertTrue(self.req("/status?id=nope&after=1")["unknown"])

    def test_cancel(self):
        keep = self.req("/send", {"text": "keep me"})
        drop = self.req("/send", {"text": "drop me"})
        self.assertEqual(self.req("/cancel", {"id": drop["id"]})["result"], "stopped")
        st = self.req(f"/status?id={drop['id']}&after={drop['after']}")
        self.assertTrue(st["done"])
        self.assertEqual(st["messages"], [])
        # the other question is untouched and still gets its answer
        self.assertIn("keep me", self.wait_done(keep)["messages"][0]["text"])
        time.sleep(0.4)  # past the mock's delay: the cancelled one still never answers
        self.assertEqual(self.req(f"/status?id={drop['id']}&after={drop['after']}")["messages"], [])
        rows = [json.loads(line) for line in open(self.backend.log)]
        self.assertTrue(any(r.get("cancelled") and r["id"] == drop["id"] for r in rows))
        self.assertFalse(any(r.get("delivered") and r["id"] == drop["id"] for r in rows))
        # nothing left to cancel: already cancelled, already answered, unknown, no id
        for rid in (drop["id"], keep["id"], "nope", ""):
            self.assertEqual(self.req("/cancel", {"id": rid})["result"], "nothing running")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/cancel", {"id": drop["id"]}, headers={"Authorization": "Bearer nope"})
        self.assertEqual(e.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
