"""MRK-1 (0.9.38): TagMender's own mark writer (tag_albums.write_tagmender) leaves one mark per
file - the mark in another letter case goes. An earlier Picard plugin wrote TXXX:tagmender
(MP3) or ----:com.apple.iTunes:tagmender (M4A) beside TagMender's TAGMENDER: two marks that
disagree."""
import os as _os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="tm-state-")
_os.environ["TAGMENDER_NO_FETCH"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mutagen  # noqa: E402
from mutagen.id3 import ID3, TXXX  # noqa: E402
from mutagen.mp4 import MP4, MP4FreeForm  # noqa: E402
import tag_albums as ta  # noqa: E402


def audio(p):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=1",
                    "-ar", "44100", str(p), "-y"], check=True)


class OneMark(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def marks(self, p):
        out = []
        for k, v in mutagen.File(p).tags.items():
            name = k[5:] if k.startswith("TXXX:") else k.replace("----:com.apple.iTunes:", "")
            if name.lower().startswith("tagmender"):
                vals = getattr(v, "text", v)
                out.append((name, [x.decode() if isinstance(x, bytes) else str(x) for x in vals]))
        return sorted(out)

    def test_mp3(self):
        p = self.dir / "01.mp3"
        audio(p)
        t = ID3(p)
        for desc, val in (("TAGMENDER", "Partial"), ("tagmender", "Partial"),
                          ("tagmender_reason", "ambiguous_release: x"), ("TAGMENDER_REASON", "ambiguous_release: x")):
            t.add(TXXX(encoding=3, desc=desc, text=[val]))
        t.save(p)
        ta.write_tagmender(p, "Resolved")
        self.assertEqual(self.marks(p), [("TAGMENDER", ["Resolved"])])
        ta.write_tagmender(p, "Unresolved", "no_candidate: nothing lists it")
        self.assertEqual(self.marks(p), [("TAGMENDER", ["Unresolved"]),
                                         ("TAGMENDER_REASON", ["no_candidate: nothing lists it"])])

    def test_m4a(self):
        p = self.dir / "01.m4a"
        audio(p)
        f = MP4(p)
        f["----:com.apple.iTunes:TAGMENDER"] = [MP4FreeForm(b"Partial")]
        f["----:com.apple.iTunes:tagmender"] = [MP4FreeForm(b"Partial")]
        f["----:com.apple.iTunes:tagmender_reason"] = [MP4FreeForm(b"ambiguous_release: x")]
        f.save()
        ta.write_tagmender(p, "Resolved")
        self.assertEqual(self.marks(p), [("TAGMENDER", ["Resolved"])])

    def test_other_tags_kept(self):
        p = self.dir / "01.mp3"
        audio(p)
        t = ID3(p)
        t.add(TXXX(encoding=3, desc="DISCOGS_RELEASE_ID", text=["123"]))
        t.add(TXXX(encoding=3, desc="tagmender", text=["Partial"]))
        t.save(p)
        ta.write_tagmender(p, "Resolved")
        self.assertEqual(list(ID3(p)["TXXX:DISCOGS_RELEASE_ID"].text), ["123"])


if __name__ == "__main__":
    unittest.main()
