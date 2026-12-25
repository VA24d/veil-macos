"""macOS pasteboard backend: UTI mapping, detect() dispatch, error hygiene.

The pure tests never touch the pasteboard. The round-trip class needs the real general
pasteboard, so it is opt-in (macOS and VEIL_TEST_PASTEBOARD=1) and puts back the user's current
clipboard string afterwards. Synthetic text only.
"""

import contextlib
import os
import struct
import sys
import threading
from types import SimpleNamespace
from typing import ClassVar

import pytest

from tests.unit.test_imagemeta import build_png
from veil import cli
from veil.clip import commands, macwatch, pasteboard
from veil.clip import io as clipio
from veil.clip import pasteboard as pb
from veil.clip.imagemeta import ImageFormat, strip
from veil.clip.io import ClipContent, Kind, Selection, classify, detect, plain_only
from veil.clip.pasteboard import (
    AUTO_GENERATED,
    CONCEALED,
    SOURCE,
    TRANSIENT,
    PasteboardClipboard,
    map_types,
)
from veil.errors import ClipboardError, ClipboardTimeoutError, ImageError
from veil.exitcodes import ExitCode

SYNTHETIC = "Hi, I'm Jane Doe (jane.doe@xyz.example.test)\n"


def _tiny_bmp() -> bytes:
    header = b"BM" + struct.pack("<IHHI", 58, 0, 0, 54)
    dib = struct.pack("<IIIHHIIIIII", 40, 1, 1, 1, 24, 0, 4, 2835, 2835, 0, 0)
    return header + dib + b"\x11\x22\x33\x00"


def kind_of(utis):
    return classify(map_types(utis).names)[0]


class TestMapTypes:
    def test_plain_utis_map_to_classify_names(self):
        mapped = map_types(["public.utf8-plain-text", "public.plain-text", "NSStringPboardType"])
        assert mapped.names == ("text/plain;charset=utf-8", "text/plain", "string")
        assert classify(mapped.names) == (Kind.TEXT, "text/plain;charset=utf-8")
        assert mapped.originals["text/plain;charset=utf-8"] == "public.utf8-plain-text"

    def test_utf16_text_alone_is_text_and_read_through_its_own_uti(self):
        mapped = map_types(["public.utf16-plain-text"])
        assert classify(mapped.names) == (Kind.TEXT, "text/plain")
        assert mapped.originals["text/plain"] == "public.utf16-plain-text"

    def test_rich_utis(self):
        for uti in ("public.rtf", "com.apple.flat-rtfd", "public.rtfd", "public.html"):
            assert kind_of([uti]) is Kind.RICH_ONLY
        assert map_types(["com.apple.flat-rtfd"]).names == ("application/x-apple-rtfd",)
        assert map_types(["public.rtf"]).names == ("application/rtf",)
        assert map_types(["public.html"]).names == ("text/html",)

    def test_text_wins_over_rich_and_images(self):
        assert kind_of(["public.html", "public.rtf", "public.utf8-plain-text"]) is Kind.TEXT
        assert kind_of(["public.png", "public.utf8-plain-text"]) is Kind.TEXT

    def test_images_and_files_classification(self):
        for uti in (
            "public.png",
            "public.jpeg",
            "public.tiff",
            "public.heic",
            "com.compuserve.gif",
        ):
            assert kind_of([uti]) is Kind.IMAGE
        assert kind_of(["public.png", "public.tiff"]) is Kind.IMAGE
        assert kind_of(["public.file-url"]) is Kind.NON_TEXT

    def test_empty(self):
        assert kind_of([]) is Kind.EMPTY
        assert map_types([]).total == 0

    def test_markers_are_dropped_and_secret_noted(self):
        utis = ["public.utf8-plain-text", CONCEALED, SOURCE]
        mapped = map_types(utis)
        assert mapped.names == ("text/plain;charset=utf-8",)
        assert mapped.secret is True
        assert mapped.total == 3

    @pytest.mark.parametrize(
        "marker",
        [TRANSIENT, AUTO_GENERATED, SOURCE],
    )
    def test_other_markers_are_not_secret(self, marker):
        mapped = map_types(["public.utf8-plain-text", marker])
        assert mapped.secret is False
        assert mapped.names == ("text/plain;charset=utf-8",)

    def test_only_markers_is_empty(self):
        assert kind_of([CONCEALED, TRANSIENT]) is Kind.EMPTY

    def test_veils_own_write_is_plain_only(self):
        veil_types = [TRANSIENT, AUTO_GENERATED, CONCEALED, SOURCE, "public.utf8-plain-text"]
        assert plain_only(map_types(veil_types).names)

    def test_rich_alongside_text_is_not_plain_only(self):
        assert not plain_only(map_types(["public.utf8-plain-text", "public.html"]).names)


class TestDetect:
    def test_darwin_picks_the_pasteboard(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        board = detect({}, lambda _name: None)
        assert isinstance(board, PasteboardClipboard)
        assert board.name == "pasteboard"

    def test_linux_without_tools_error_mentions_macos(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        with pytest.raises(ClipboardError, match="macOS"):
            detect({}, lambda _name: None)

    def test_linux_still_picks_xsel(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        board = detect({"DISPLAY": ":0"}, lambda name: "/bin/xsel" if name == "xsel" else None)
        assert isinstance(board, clipio.XselClipboard)


def _oriented_tiff_2x1(orientation: int = 6) -> bytes:
    """Minimal little-endian 2x1 RGB TIFF with an EXIF Orientation tag."""
    ifd_offset = 8
    count = 9
    data_offset = ifd_offset + 2 + count * 12 + 4
    entries = [
        (256, 4, 1, 2),  # ImageWidth = 2
        (257, 4, 1, 1),  # ImageLength = 1
        (258, 3, 1, 8),  # BitsPerSample = 8
        (259, 3, 1, 1),  # Compression = None
        (262, 3, 1, 2),  # Photometric = RGB
        (273, 4, 1, data_offset),  # StripOffsets
        (274, 3, 1, orientation),  # Orientation
        (277, 3, 1, 3),  # SamplesPerPixel = 3
        (279, 4, 1, 6),  # StripByteCounts
    ]
    ifd = bytearray(struct.pack("<H", count))
    for tag, typ, cnt, val in entries:
        ifd.extend(struct.pack("<HHII", tag, typ, cnt, val))
    ifd.extend(struct.pack("<I", 0))
    pixels = b"\xff\x00\x00\x00\x00\xff"
    return b"II*\x00" + struct.pack("<I", ifd_offset) + bytes(ifd) + pixels


class TestImageIOAndErrors:
    def test_convert_to_png_releases_cf_objects_on_error(self, monkeypatch):
        released: list[int] = []

        class FakeCF:
            @staticmethod
            def CFDataCreate(_alloc, _raw, _n):
                return 101

            @staticmethod
            def CFDataCreateMutable(_alloc, _n):
                return 102

            @staticmethod
            def CFStringCreateWithCString(_alloc, _s, _enc):
                return 103

            @staticmethod
            def CFRelease(obj):
                released.append(obj)

        class FakeIIO:
            @staticmethod
            def CGImageSourceCreateWithData(_d, _opts):
                return 201

            @staticmethod
            def CGImageSourceCreateImageAtIndex(_src, _idx, _opts):
                return 202

            @staticmethod
            def CGImageDestinationCreateWithData(_dst, _uti, _n, _opts):
                return 203

            @staticmethod
            def CGImageDestinationAddImage(_dst, _img, _props):
                return None

            @staticmethod
            def CGImageDestinationFinalize(_dst):
                return False

        monkeypatch.setattr(pasteboard, "_imageio", lambda: (FakeCF, FakeIIO))
        monkeypatch.setattr(pasteboard, "_pixel_size", lambda *_a: (2, 2))
        with pytest.raises(ImageError, match="encode image as PNG"):
            pasteboard._convert_to_png(b"fake-tiff-bytes")
        assert set(released) == {101, 102, 103, 201, 202, 203}

    @pytest.mark.parametrize(
        ("size", "ok"),
        [
            ((10000, 10000), True),  # exactly the pixel limit
            ((10001, 10000), False),
            ((50000, 50000), False),
            ((40000, 1), False),  # over the side limit
            ((0, 5), False),
        ],
    )
    def test_pixel_limit_is_checked_before_decoding(self, monkeypatch, size, ok):
        decoded: list[bool] = []

        class FakeCF:
            CFDataCreate = staticmethod(lambda *_a: 101)
            CFRelease = staticmethod(lambda _o: None)

        class FakeIIO:
            CGImageSourceCreateWithData = staticmethod(lambda *_a: 201)

            @staticmethod
            def CGImageSourceCreateImageAtIndex(*_a):
                decoded.append(True)
                return None

        monkeypatch.setattr(pasteboard, "MAX_IMAGE_PIXELS", 100_000_000)
        monkeypatch.setattr(pasteboard, "_imageio", lambda: (FakeCF, FakeIIO))
        monkeypatch.setattr(pasteboard, "_pixel_size", lambda *_a: size)
        monkeypatch.setattr(pasteboard, "_thumbnail_options", lambda *_a: (None, None))
        with pytest.raises(ImageError) as info:
            pasteboard._convert_to_png(b"x")
        # the in-limit case reaches the decoder (which this fake refuses); the others never do
        assert bool(decoded) is ok
        assert ("too many pixels" in str(info.value)) is (not ok and size[0] > 0)

    @pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO is macOS only")
    def test_real_imageio_reads_the_size_from_the_header(self):
        cf, iio = pasteboard._imageio()
        raw = _oriented_tiff_2x1()
        data = cf.CFDataCreate(None, raw, len(raw))
        src = iio.CGImageSourceCreateWithData(data, None)
        assert pasteboard._pixel_size(cf, iio, src) == (2, 1)
        cf.CFRelease(src)
        cf.CFRelease(data)

    @pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO is macOS only")
    def test_real_imageio_refuses_a_header_claiming_huge_dimensions(self):
        # Current ImageIO already rejects a truncated file that declares 50000x50000; either
        # way no bitmap is allocated and the copy fails closed.
        header = bytearray(_oriented_tiff_2x1())
        header[18:22] = struct.pack("<I", 50000)  # ImageWidth
        header[30:34] = struct.pack("<I", 50000)  # ImageLength
        with pytest.raises(ImageError):
            pasteboard._convert_to_png(bytes(header))

    @pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO is macOS only")
    def test_real_imageio_converts_bmp_to_png_and_strips_clean(self):
        png = pasteboard._convert_to_png(_tiny_bmp())
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        res = strip(png, ImageFormat.PNG)
        assert res.data.startswith(b"\x89PNG\r\n\x1a\n")

    @pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO is macOS only")
    def test_real_imageio_applies_exif_orientation(self):
        png = pasteboard._convert_to_png(_oriented_tiff_2x1(orientation=6))
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        # IHDR sits at bytes 16..24 (width, height): 2x1 rotated 90 deg CW becomes 1x2.
        width, height = struct.unpack(">II", png[16:24])
        assert (width, height) == (1, 2)

    @pytest.mark.skipif(sys.platform != "darwin", reason="ImageIO is macOS only")
    def test_real_imageio_rejects_corrupt_bytes(self):
        with pytest.raises(ImageError):
            pasteboard._convert_to_png(b"not an image")


class TestErrorsHideText:
    def test_primary_is_empty_without_touching_appkit(self):
        board = PasteboardClipboard()
        assert board.read(Selection.PRIMARY) == ClipContent(Kind.EMPTY)
        board.clear(Selection.PRIMARY)  # a no-op

    def test_unencodable_text_error_has_no_text(self, monkeypatch):
        bad = "Jane Doe \ud800"  # a lone surrogate cannot be UTF-8
        for platform in ("darwin", "linux"):
            monkeypatch.setattr(sys, "platform", platform)
            pasteboard._runtime.cache_clear()
            try:
                with pytest.raises(ClipboardError) as caught:
                    pasteboard._ns_string(bad)
            finally:
                pasteboard._runtime.cache_clear()
            assert "Jane" not in str(caught.value)

    def test_non_darwin_runtime_error_is_fixed(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        pasteboard._runtime.cache_clear()
        try:
            with pytest.raises(ClipboardError) as caught:
                PasteboardClipboard().write_text(SYNTHETIC.replace("\n", ""))
        finally:
            pasteboard._runtime.cache_clear()
        assert "Jane" not in str(caught.value)
        assert "macOS" in str(caught.value)

    def test_clipcontent_repr_hides_text_and_bytes(self):
        assert "Jane" not in repr(ClipContent(Kind.TEXT, SYNTHETIC))
        img = ClipContent(Kind.IMAGE, image=b"secret-pixels", image_format=ImageFormat.PNG)
        assert "secret-pixels" not in repr(img)
        assert "13 bytes" in repr(img)


live = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("VEIL_TEST_PASTEBOARD") != "1",
    reason="real pasteboard: macOS with VEIL_TEST_PASTEBOARD=1",
)


class TestReadTimeout:
    """A lazy owner that never answers (fakes only: no real pasteboard)."""

    @pytest.fixture
    def owner(self, monkeypatch):
        """A fake pasteboard whose string read blocks while `owner.hung` is set."""

        class Owner:
            hung = True
            release = threading.Event()
            written: ClassVar[list[str]] = []
            types: ClassVar[list[str]] = ["public.utf8-plain-text"]
            count = 1
            pooled: ClassVar[list[threading.Thread]] = []
            readers: ClassVar[list[threading.Thread]] = []
            # One callable per hung read, run by the reader just before it blocks: another
            # app copying while the owner hangs.
            on_hang: ClassVar[list] = []

        @contextlib.contextmanager
        def pool():
            Owner.pooled.append(threading.current_thread())
            yield

        def msg(obj, selector, *args, **_kwargs):
            if selector == "changeCount":
                return Owner.count
            if selector == "stringForType:" and args[0] == "public.utf8-plain-text":
                Owner.readers.append(threading.current_thread())
                if Owner.hung:
                    if Owner.on_hang:
                        Owner.on_hang.pop(0)()
                    Owner.release.wait()
                return 1
            if selector == "lengthOfBytesUsingEncoding:":
                return 9
            return 0

        monkeypatch.setattr(pb, "READ_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(pb, "_pool", pool)
        monkeypatch.setattr(pb, "_cocoa_multithreaded", lambda: None)
        monkeypatch.setattr(pb, "_stuck", [])
        monkeypatch.setattr(pb, "_pasteboard", lambda: 1)
        monkeypatch.setattr(pb, "_types", lambda _board: list(Owner.types))
        monkeypatch.setattr(pb, "_ns_string", lambda text: text)
        monkeypatch.setattr(pb, "_msg", msg)
        monkeypatch.setattr(pb, "_copy_utf8", lambda _s, _n: "synthetic")

        def write(_board, _text):
            Owner.written.append("write_text")
            Owner.count += 1

        def clear(_board, _selection=None):
            Owner.written.append("clear")
            Owner.types.clear()
            Owner.count += 1

        monkeypatch.setattr(pb.PasteboardClipboard, "write_text", write)
        monkeypatch.setattr(pb.PasteboardClipboard, "clear", clear)
        Owner.types[:] = ["public.utf8-plain-text"]
        yield Owner
        # Finish the abandoned threads while the fakes are still in place.
        Owner.release.set()
        for thread in threading.enumerate():
            if thread.name == "veil-pasteboard-read":
                thread.join(5)

    def test_reads_run_on_a_worker_thread_inside_its_own_pool(self, owner):
        owner.hung = False
        assert pb.PasteboardClipboard().read().text == "synthetic"
        (reader,) = owner.readers
        assert reader is not threading.current_thread()
        assert reader in owner.pooled

    def test_a_new_copy_after_a_hang_is_read_normally(self, owner):
        board = pb.PasteboardClipboard()
        with pytest.raises(ClipboardError, match="did not answer"):
            board.read()
        owner.hung = False
        owner.count += 1  # another app copied; the old thread is still stuck
        assert board.read().text == "synthetic"

    def test_the_same_change_count_fails_at_once(self, owner):
        board = pb.PasteboardClipboard()
        with pytest.raises(ClipboardError, match="did not answer"):
            board.read()
        owner.hung = False
        with pytest.raises(ClipboardError, match="still holding"):
            board.read()
        assert len(owner.readers) == 1

    def test_at_the_cap_no_thread_is_started_until_one_returns(self, owner):
        board = pb.PasteboardClipboard()
        for _ in range(pb.MAX_STUCK_READERS):
            owner.count += 1
            with pytest.raises(ClipboardError, match="did not answer"):
                board.read()
        owner.hung = False
        owner.count += 1
        with pytest.raises(ClipboardError, match="still holding"):
            board.read()
        assert len(owner.readers) == pb.MAX_STUCK_READERS
        owner.release.set()  # the hung apps answer or quit
        for thread, _ in pb._stuck:
            thread.join(5)
        assert board.read().text == "synthetic"

    def test_a_copy_made_while_the_owner_hangs_is_read_not_cleared(self, owner):
        def another_app_copies():
            owner.count += 1
            owner.hung = False

        owner.on_hang[:] = [another_app_copies]
        assert pb.PasteboardClipboard().read().text == "synthetic"
        assert len(owner.readers) == 2
        assert owner.written == []  # nothing was scrubbed

    def test_an_unchanged_count_after_the_timeout_raises_without_a_second_read(self, owner):
        with pytest.raises(ClipboardTimeoutError, match="did not answer"):
            pb.PasteboardClipboard().read()
        assert len(owner.readers) == 1

    def test_the_error_is_for_the_copy_that_timed_out(self, owner):
        owner.on_hang[:] = [lambda: setattr(owner, "count", owner.count + 1)]
        with pytest.raises(ClipboardTimeoutError, match="did not answer"):
            pb.PasteboardClipboard().read()
        # The second copy hung as well, with no newer copy behind it: no third read.
        assert len(owner.readers) == 2
        assert [count for _, count in pb._stuck] == [1, 2]

    def test_a_series_of_hanging_copies_is_read_a_bounded_number_of_times(self, owner, monkeypatch):
        monkeypatch.setattr(pb, "MAX_READ_ATTEMPTS", 2)  # below the cap of stuck readers
        owner.on_hang[:] = [lambda: setattr(owner, "count", owner.count + 1)] * 5
        with pytest.raises(ClipboardTimeoutError, match="did not answer"):
            pb.PasteboardClipboard().read()
        assert len(owner.readers) == 2  # waited 2 * READ_TIMEOUT_SECONDS, not for every copy

    @pytest.mark.parametrize(
        "types",
        [
            pytest.param(["public.utf8-plain-text", CONCEALED], id="password"),
            pytest.param([CONCEALED, "public.png"], id="concealed-image"),
            pytest.param(["public.file-url"], id="copied-file"),
            pytest.param(
                [TRANSIENT, AUTO_GENERATED, CONCEALED, SOURCE, "public.utf8-plain-text"],
                id="veils-own-write",
            ),
            pytest.param([TRANSIENT], id="markers-only"),
        ],
    )
    def test_at_the_cap_what_veil_leaves_alone_is_not_cleared(self, owner, types):
        board = pb.PasteboardClipboard()
        for _ in range(pb.MAX_STUCK_READERS):
            owner.count += 1
            with pytest.raises(ClipboardError, match="did not answer"):
                board.read()
        owner.hung = False
        owner.count += 1
        owner.types[:] = types
        content = board.read()  # decided from the types: no thread, no app asked
        assert content.text is None
        assert len(owner.readers) == pb.MAX_STUCK_READERS
        assert commands._skip(content, Selection.CLIPBOARD, commands.Action.SANITIZE) is not None

    def test_below_the_cap_a_concealed_copy_is_read_as_usual(self, owner):
        board = pb.PasteboardClipboard()
        with pytest.raises(ClipboardError, match="did not answer"):
            board.read()
        owner.hung = False
        owner.count += 1
        owner.types[:] = ["public.utf8-plain-text", CONCEALED]
        # Not refused, so the normal read decides (it recognises veil's own write by its source
        # marker, and the watcher then consumes it).
        content = board.read()
        assert content.secret
        assert content.text == "synthetic"
        assert len(owner.readers) == 2

    def test_at_the_cap_text_is_still_refused(self, owner):
        board = pb.PasteboardClipboard()
        for _ in range(pb.MAX_STUCK_READERS):
            owner.count += 1
            with pytest.raises(ClipboardError, match="did not answer"):
                board.read()
        owner.count += 1
        owner.types[:] = ["public.utf8-plain-text", "public.html"]
        with pytest.raises(ClipboardTimeoutError, match="still holding"):
            board.read()

    def test_the_result_of_a_hotkey_run_is_not_cleared_by_a_capped_watcher(
        self, owner, monkeypatch
    ):
        sent = []
        board = pb.PasteboardClipboard()
        monkeypatch.setattr("veil.clip.io.detect", lambda: board)
        monkeypatch.setattr("veil.clip.notify.detect", lambda: SimpleNamespace(notify=sent.append))
        for _ in range(pb.MAX_STUCK_READERS):
            owner.count += 1
            with pytest.raises(ClipboardError, match="did not answer"):
                board.read()
        # Another process (the hotkey run) wrote veil's output.
        owner.count += 1
        owner.types[:] = [TRANSIENT, AUTO_GENERATED, CONCEALED, SOURCE, "public.utf8-plain-text"]
        assert cli.sanitize_auto() == ExitCode.OK
        assert owner.written == []
        assert sent == []

    @pytest.mark.parametrize("stuck", [1, pb.MAX_STUCK_READERS])
    def test_an_empty_pasteboard_reads_as_empty_without_a_thread(self, owner, monkeypatch, stuck):
        board = pb.PasteboardClipboard()
        for _ in range(stuck):
            owner.count += 1
            with pytest.raises(ClipboardError, match="did not answer"):
                board.read()
        started = []
        monkeypatch.setattr(pb, "_cocoa_multithreaded", lambda: started.append(1))
        owner.types.clear()
        owner.count += 1  # the scrub after the timeout
        assert board.read().kind is Kind.EMPTY
        assert started == []  # a reader would have been started first
        assert len(owner.readers) == stuck

    def test_the_reader_thread_is_a_daemon(self, owner, monkeypatch):
        owner.hung = False
        made = []

        class Spy(threading.Thread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                made.append(self)

        monkeypatch.setattr(
            pb,
            "threading",
            SimpleNamespace(Thread=Spy, Lock=threading.Lock, Event=threading.Event),
        )
        pb.PasteboardClipboard().read()
        (reader,) = made
        assert reader.daemon is True  # a read that never returns must not keep veil alive

    def test_a_result_after_the_timeout_is_dropped(self, monkeypatch):
        release = threading.Event()
        workers = []

        class Thread(threading.Thread):
            def start(self):
                workers.append(self)
                super().start()

        class LateEvent:
            """The wait times out, and the worker then finishes before the caller goes on."""

            def set(self):
                pytest.fail("an abandoned result must not be stored")

            def wait(self, _timeout):
                # The worker is released only once the caller holds no result.
                return False

        class Lock:
            """Lets the worker finish right after the caller has marked it abandoned."""

            def __init__(self):
                self._lock = threading.Lock()

            def __enter__(self):
                self._lock.acquire()

            def __exit__(self, *_exc):
                self._lock.release()
                if threading.current_thread() is threading.main_thread():
                    release.set()
                    workers[0].join(5)

        monkeypatch.setattr(pb, "_stuck", [])
        monkeypatch.setattr(pb, "_pool", contextlib.nullcontext)
        monkeypatch.setattr(pb, "_cocoa_multithreaded", lambda: None)
        monkeypatch.setattr(
            pb, "threading", SimpleNamespace(Thread=Thread, Lock=Lock, Event=LateEvent)
        )
        with pytest.raises(ClipboardError, match="did not answer"):
            pb._bounded(lambda: release.wait(5) and "late", [1])
        assert not workers[0].is_alive()

    def test_the_scrub_never_asks_an_app_for_data(self, monkeypatch):
        sent = []

        def msg(_obj, selector, *_args, **_kwargs):
            sent.append(selector)
            return 1

        monkeypatch.setattr(pb, "_pool", contextlib.nullcontext)
        monkeypatch.setattr(pb, "_pasteboard", lambda: 1)
        monkeypatch.setattr(pb, "_ns_string", lambda text: text)
        monkeypatch.setattr(pb, "_msg", msg)
        monkeypatch.setattr(pb.recent, "remember", lambda _text: None)
        assert commands.fail_closed(pb.PasteboardClipboard()) is commands.Scrub.CLEARED
        assert set(sent) == {"clearContents", "setString:forType:"}

    def test_an_error_in_the_worker_reaches_the_caller(self, owner):
        owner.hung = False
        with pytest.raises(ClipboardError, match="too large"):
            pb.PasteboardClipboard(limit=1).read()

    def test_watcher_clears_the_clipboard_notifies_and_keeps_going(
        self, owner, monkeypatch, capsys
    ):
        sent = []
        board = pb.PasteboardClipboard()
        monkeypatch.setattr("veil.clip.io.detect", lambda: board)
        monkeypatch.setattr("veil.clip.notify.detect", lambda: SimpleNamespace(notify=sent.append))
        # A copy, veil's own scrub, a second hung copy, veil's scrub.
        counts = iter([1, 2, 3, 4, 5])
        clock = iter([True, True, True, True, False])
        codes = []

        def on_copy():
            if len(codes) == 2:
                owner.types[:] = ["public.utf8-plain-text"]
            codes.append(cli.sanitize_auto())

        monkeypatch.setattr(macwatch, "CLOCK_CHECK_SECONDS", 0.0)
        macwatch.run(
            lambda: next(counts),
            on_copy,
            lambda: next(clock),
            idle=lambda: 0.0,
            sleep=lambda _s: None,
        )
        assert codes == [ExitCode.CLIPBOARD, ExitCode.OK, ExitCode.CLIPBOARD, ExitCode.OK]
        assert len(owner.readers) == 2  # the scrubbed, empty pasteboard needed none
        assert owner.written == ["write_text", "clear"] * 2
        assert [m.summary for m in sent] == ["veil error: clipboard cleared"] * 2
        err = capsys.readouterr().err
        assert "clipboard cleared (fail closed)" in err
        assert "synthetic" not in err
        assert "/Users/" not in err

    def test_a_copy_that_lands_before_the_read_is_the_one_recorded(self, owner, monkeypatch):
        def types(_board):
            owner.count = 2  # another app copies after the caller read the count
            return list(owner.types)

        monkeypatch.setattr(pb, "_types", types)
        board = pb.PasteboardClipboard()
        with pytest.raises(ClipboardTimeoutError, match="did not answer"):
            board.read()
        assert [count for _, count in pb._stuck] == [2]
        with pytest.raises(ClipboardTimeoutError, match="still holding"):
            board.read()
        assert len(owner.readers) == 1

    @pytest.mark.parametrize("already", [False, True])
    def test_cocoa_is_made_multithreaded_only_when_needed(self, monkeypatch, already):
        sent = []

        def msg(_obj, selector, *_args, **_kwargs):
            sent.append(selector)
            return already if selector == "isMultiThreaded" else 1

        monkeypatch.setattr(pb, "_pool", contextlib.nullcontext)
        monkeypatch.setattr(pb, "_class", lambda _name: 1)
        monkeypatch.setattr(pb, "_msg", msg)
        pb._cocoa_multithreaded.__wrapped__()
        started = [] if already else ["alloc", "init", "start", "release"]
        assert sent == ["isMultiThreaded", *started]

    def test_restore_key_timeout_clears_the_clipboard_and_notifies(
        self, owner, monkeypatch, capsys
    ):
        sent = []
        monkeypatch.setattr("veil.clip.io.detect", pb.PasteboardClipboard)
        monkeypatch.setattr("veil.clip.history.detect", lambda: None)
        monkeypatch.setattr("veil.clip.notify.detect", lambda: SimpleNamespace(notify=sent.append))
        assert cli.main(["clip", "restore"]) == ExitCode.CLIPBOARD
        assert owner.written == ["write_text", "clear"]
        assert [m.summary for m in sent] == ["veil error: clipboard cleared"]
        assert "unchanged" not in sent[0].body
        err = capsys.readouterr().err
        assert "clipboard cleared (fail closed)" in err
        assert "unchanged" not in err

    def test_hotkey_run_fails_closed(self, owner, monkeypatch):
        monkeypatch.setattr("veil.clip.io.detect", pb.PasteboardClipboard)
        assert cli.main(["clip", "sanitize", "--no-notify"]) == ExitCode.CLIPBOARD
        assert owner.written == ["write_text", "clear"]


@live
class TestRealPasteboard:
    @pytest.fixture(autouse=True)
    def keep_user_clipboard(self, monkeypatch):
        from veil.clip import recent

        monkeypatch.setattr(recent, "remember", lambda _text: None)  # never the runtime dir
        monkeypatch.setattr(recent, "remember_bytes", lambda _data: None)
        board = PasteboardClipboard()
        before = board.read()
        yield
        if before.kind is Kind.TEXT and before.text is not None:
            board.write_text(before.text)
        elif before.kind is Kind.IMAGE and before.image is not None and before.image_format:
            board.write_image(before.image, before.image_format)
        else:
            board.clear()

    def test_round_trip(self):
        board = PasteboardClipboard()
        count = pasteboard.change_count()
        board.write_text(SYNTHETIC)
        assert pasteboard.change_count() > count
        got = board.read()
        assert got.kind is Kind.TEXT
        assert got.text == SYNTHETIC
        assert got.plain_only is True
        assert got.secret is False  # veil's own concealed marker is not a password
        assert got.type_count >= 4  # macOS adds NSStringPboardType itself

    def test_image_round_trip_and_markers(self):
        png, _ = build_png()
        board = PasteboardClipboard()
        count = pasteboard.change_count()
        board.write_image(png, ImageFormat.PNG)
        assert pasteboard.change_count() > count
        got = board.read()
        assert got.kind is Kind.IMAGE
        assert got.image == png
        assert got.image_format is ImageFormat.PNG
        assert got.image_converted is False
        assert got.secret is False
        with pasteboard._pool():
            utis = set(pasteboard._types(pasteboard._pasteboard()))
        assert {"public.png", TRANSIENT, AUTO_GENERATED, CONCEALED, SOURCE} <= utis
        assert "public.utf8-plain-text" not in utis

    def test_marker_types_present(self):
        board = PasteboardClipboard()
        board.write_text(SYNTHETIC)
        with pasteboard._pool():
            utis = pasteboard._types(pasteboard._pasteboard())
        assert {"public.utf8-plain-text", TRANSIENT, AUTO_GENERATED, CONCEALED, SOURCE} <= set(utis)

    def test_nul_and_unicode_survive(self):
        board = PasteboardClipboard()
        text = "Jane\x00Doe ஜேன் \U0001f600"
        board.write_text(text)
        assert board.read().text == text

    def test_clear_makes_it_empty(self):
        board = PasteboardClipboard()
        board.write_text(SYNTHETIC)
        board.clear()
        assert board.read().kind is Kind.EMPTY

    def test_size_limit_refuses_before_copying(self):
        board = PasteboardClipboard(limit=16)
        board.write_text("Jane Doe " * 10)
        with pytest.raises(ClipboardError) as caught:
            board.read()
        assert "Jane" not in str(caught.value)

    def test_primary_is_empty(self):
        PasteboardClipboard().write_text(SYNTHETIC)
        assert PasteboardClipboard().read(Selection.PRIMARY).kind is Kind.EMPTY
