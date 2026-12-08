"""overlay_local.py: the desktop overlay's store for chats with its Discord switch off."""
import os, shutil, sys, tempfile, time, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import overlay_local as ol  # noqa: E402


class LocalStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir, self.files = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.saved = ol.DIR, ol.TRIM_AT
        ol.DIR = os.path.join(self.dir, "overlay_local")

    def tearDown(self):
        ol.DIR, ol.TRIM_AT = self.saved
        shutil.rmtree(self.dir)
        shutil.rmtree(self.files)

    def file(self, name, data=b"x"):
        path = os.path.join(self.files, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_ids_increase(self):
        ids = [int(ol.new_id()) for _ in range(50)]
        self.assertEqual(ids, sorted(set(ids)))
        # a snowflake for about now
        self.assertLess(abs((ids[0] >> 22) / 1000 + 1420070400 - time.time()), 60)
        with open(os.path.join(ol.DIR, "seq"), "w") as f:
            f.write(str(ids[-1] + 10 ** 9))  # a clock that went backwards still moves forward
        self.assertGreater(int(ol.new_id()), ids[-1] + 10 ** 9)

    def test_post_and_since(self):
        q = ol.post("what is this", images=[self.file("q.jpg")], who="owner", device="laptop")
        a = ol.post("a cat")
        b = ol.post("here", files=[self.file("pic.png", b"png"), self.file("notes.txt", b"hi")])
        self.assertLess(int(q), int(a))
        self.assertLess(int(a), int(b))
        got = ol.since(q)
        self.assertEqual([m["id"] for m in got], [a, b])
        self.assertEqual(got[0], {"id": a, "text": "a cat", "images": [], "files": []})
        self.assertEqual(len(got[1]["images"]), 1)  # an image file the bot sends shows as an image
        self.assertEqual(got[1]["files"][0]["name"], "notes.txt")
        self.assertTrue(all(u.startswith("/media?k=") for u in got[1]["images"] + [got[1]["files"][0]["url"]]))
        self.assertEqual(ol.since(b), [])
        self.assertEqual([m["id"] for m in ol.since(0, who="owner")], [q])
        self.assertEqual(ol.since("0", who="owner")[0]["images"][0][-4:], ".jpg")

    def test_recent(self):
        ids = [ol.post(f"m{k}", who="owner" if k % 2 else "bot") for k in range(5)]
        last = ol.recent(3)
        self.assertEqual([r["id"] for r in last], ids[2:])
        self.assertEqual([r["who"] for r in last], ["bot", "owner", "bot"])
        self.assertEqual(ol.recent(0), [])
        with open(os.path.join(ol.DIR, "messages.jsonl"), "a") as f:
            f.write("not json\n")
        self.assertEqual(len(ol.recent(10)), 5)

    def test_media_path(self):
        mid = ol.post("", files=[self.file("report.pdf", b"%PDF")])
        key = ol.since(int(mid) - 1)[0]["files"][0]["url"].split("k=", 1)[1]
        path = ol.media_path(key)
        self.assertTrue(path.endswith(".pdf"))
        self.assertEqual(open(path, "rb").read(), b"%PDF")
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(os.path.join(ol.DIR, "secret"), "w") as f:
            f.write("no")
        for bad in ("", None, "nope", "../secret", "..", ".lock", "a/b", "media/../../secret", "%2e%2e", "ké"):
            self.assertIsNone(ol.media_path(bad), bad)

    def test_trim(self):
        ol.TRIM_AT = 0
        old = ol.post("old", files=[self.file("old.txt")])
        rows = ol._read()
        rows[0]["at"] -= (ol.KEEP_DAYS + 1) * 86400
        with open(os.path.join(ol.DIR, "messages.jsonl"), "w") as f:
            f.writelines(__import__("json").dumps(r) + "\n" for r in rows)
        key = rows[0]["files"][0]["key"]
        new = ol.post("new")
        self.assertEqual([r["id"] for r in ol.recent(10)], [new])
        self.assertIsNone(ol.media_path(key))
        self.assertGreater(int(new), int(old))


if __name__ == "__main__":
    unittest.main()
