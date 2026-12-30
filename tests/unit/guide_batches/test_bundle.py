"""Reading a batch's zip file."""

from __future__ import annotations

import hashlib
import io
import struct
import tracemalloc
import unicodedata
import zipfile
import zlib

import pytest

from app.guide_batches import bundle, errors, models
from tests.fixtures import guide_bundles, word_documents

CODES = models.ProblemCode
MIB = 1024 * 1024
METHODS = [
    zipfile.ZIP_DEFLATED,
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
    zipfile.ZIP_ZSTANDARD,
]


def _opened(content: bytes) -> bundle.Bundle:
    return bundle.open_bundle(io.BytesIO(content))


def _problems(content: bytes) -> list[tuple[models.ProblemCode, str | None]]:
    file = io.BytesIO(content)
    with pytest.raises(errors.RefusedBundleError) as refused:
        bundle.open_bundle(file)
    return [(problem.code, problem.file) for problem in refused.value.problems]


def _with_another(content: bytes, name: str) -> bytes:
    buffer = io.BytesIO(content)
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr(name, b"another")
    return buffer.getvalue()


def _with_damaged_data(name: str, method: int) -> bytes:
    """A bundle whose file `name` is compressed by `method`, then damaged."""
    files = {
        "manifest.json": guide_bundles.manifest(guide_bundles.guide()),
        "Claims.docx": b"a document to damage" * 10,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data, method if path == name else None)
        info = archive.getinfo(name)

    content = bytearray(buffer.getvalue())
    start = content.index(name.encode(), info.header_offset) + len(name)
    # LZMA's own header is 9 bytes: damage what follows it.
    for place in range(start + 9, start + info.compress_size):
        content[place] ^= 0xFF
    return bytes(content)


def _understated(name: str, stated: bytes, method: int) -> bytes:
    """A bundle whose file `name` unpacks to `stated` and 64MB more, but gives the size
    and checksum of `stated` alone."""
    files = {
        "manifest.json": guide_bundles.manifest(guide_bundles.guide()),
        "Claims.docx": b"document",
    }
    files[name] = stated + bytes(64 * MIB)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data, method if path == name else None)

    content = bytearray(buffer.getvalue())
    entry = content.rindex(name.encode()) - 46
    struct.pack_into("<L", content, entry + 16, zlib.crc32(stated))
    struct.pack_into("<L", content, entry + 24, len(stated))
    return bytes(content)


@pytest.fixture
def traced_memory():
    tracemalloc.start()
    yield
    tracemalloc.stop()


class TestABundle:
    def test_gives_each_guides_document(self):
        opened = _opened(
            guide_bundles.bundle(
                guide_bundles.guide("One.docx"),
                guide_bundles.guide("Two.docx"),
                One=b"first",
                Two=b"second",
            )
        )

        assert [opened.read(guide) for guide in opened.guides] == [b"first", b"second"]

    def test_can_be_a_folder_that_was_compressed_on_a_mac(self):
        listing = guide_bundles.manifest(guide_bundles.guide("docs/Claims.docx"))
        opened = _opened(
            guide_bundles.zipped(
                {
                    "Guides/manifest.json": listing,
                    "Guides/docs/Claims.docx": b"document",
                    "Guides/docs/~$Claims.docx": b"left by Word",
                    "__MACOSX/Guides/._manifest.json": b"left by macOS",
                    "__MACOSX/Guides/manifest.json": b"left by macOS",
                }
            )
        )

        assert opened.read(opened.guides[0]) == b"document"

    def test_finds_a_document_whose_accents_are_written_apart(self):
        name = "Café.docx"
        opened = _opened(
            guide_bundles.zipped(
                {
                    "manifest.json": guide_bundles.manifest(guide_bundles.guide(name)),
                    unicodedata.normalize("NFD", name): b"document",
                }
            )
        )

        assert opened.read(opened.guides[0]) == b"document"

    def test_takes_a_document_with_the_hash_the_manifest_gives(self):
        document = word_documents.minimal()
        digest = hashlib.sha256(document).hexdigest()

        opened = _opened(
            guide_bundles.bundle(guide_bundles.guide(sha256=digest), Claims=document)
        )

        assert len(opened.guides) == 1

    @pytest.mark.usefixtures("traced_memory")
    @pytest.mark.parametrize("method", METHODS)
    @pytest.mark.parametrize("name", ["manifest.json", "Claims.docx"])
    def test_unpacks_no_more_of_a_file_than_its_stated_size(self, name, method):
        listing = guide_bundles.manifest(guide_bundles.guide())
        stated = listing if name == "manifest.json" else b"document"
        content = _understated(name, stated, method)
        tracemalloc.reset_peak()

        opened = _opened(content)
        document = opened.read(opened.guides[0])

        _, peak = tracemalloc.get_traced_memory()
        assert document == b"document"
        assert peak < 32 * MIB


class TestARefusedBundle:
    def test_is_not_a_zip(self):
        assert _problems(b"not a zip") == [(CODES.INVALID_ZIP, None)]

    def test_lists_too_much_to_be_opened(self, monkeypatch):
        content = guide_bundles.zipped({"x" * 60_000 + str(n): b"" for n in range(90)})
        monkeypatch.delattr(zipfile, "ZipFile")

        assert _problems(content) == [(CODES.INVALID_ZIP, None)]

    def test_has_no_manifest(self):
        content = guide_bundles.zipped({"Claims.docx": b"document"})

        assert _problems(content) == [(CODES.INVALID_MANIFEST, None)]

    def test_has_two_manifests(self):
        listing = guide_bundles.manifest(guide_bundles.guide())
        content = guide_bundles.zipped(
            {"manifest.json": listing, "old/manifest.json": listing}
        )

        assert _problems(content) == [(CODES.INVALID_MANIFEST, None)]

    def test_says_everything_wrong_with_the_guides_at_once(self):
        content = guide_bundles.zipped(
            {
                "manifest.json": guide_bundles.manifest(
                    guide_bundles.guide("Missing.docx"),
                    guide_bundles.guide("Claims.docx", sha256="0" * 64),
                    guide_bundles.guide("Claims.docx"),
                    guide_bundles.guide("Details.docx", owner=""),
                ),
                "Claims.docx": b"document",
                "Details.docx": b"document",
                "Forgotten.docx": b"document",
            }
        )

        assert _problems(content) == [
            (CODES.INVALID_DETAILS, "Details.docx"),
            (CODES.FILE_MISSING, "Missing.docx"),
            (CODES.INVALID_DETAILS, "Claims.docx"),
            (CODES.DUPLICATE_GUIDE, "Claims.docx"),
            (CODES.FILE_NOT_LISTED, "Forgotten.docx"),
        ]

    def test_has_a_document_the_manifest_does_not_list(self):
        content = guide_bundles.zipped(
            {
                "manifest.json": guide_bundles.manifest(guide_bundles.guide()),
                "Claims.docx": b"document",
                "Forgotten.docx": b"document",
                "notes.txt": b"not a guide",
            }
        )

        assert _problems(content) == [(CODES.FILE_NOT_LISTED, "Forgotten.docx")]

    def test_names_a_document_outside_itself(self):
        content = guide_bundles.zipped(
            {
                "Guides/manifest.json": guide_bundles.manifest(
                    guide_bundles.guide("../Claims.docx")
                ),
                "Claims.docx": b"document",
            }
        )

        assert _problems(content) == [
            (CODES.FILE_MISSING, "../Claims.docx"),
            (CODES.FILE_NOT_LISTED, "Claims.docx"),
        ]

    def test_has_a_document_outside_the_manifests_folder(self):
        content = guide_bundles.zipped(
            {
                "Guides/manifest.json": guide_bundles.manifest(guide_bundles.guide()),
                "Guides/Claims.docx": b"document",
                "Claims.docx": b"another of the same name",
                "Old/Forgotten.docx": b"document",
            }
        )

        assert _problems(content) == [
            (CODES.FILE_NOT_LISTED, "Claims.docx"),
            (CODES.FILE_NOT_LISTED, "Old/Forgotten.docx"),
        ]

    def test_has_only_its_manifests_problem_when_that_names_no_document(self):
        content = guide_bundles.zipped(
            {"manifest.json": b"{", "Claims.docx": b"document"}
        )

        assert _problems(content) == [(CODES.INVALID_MANIFEST, "manifest.json")]

    @pytest.mark.filterwarnings("ignore:Duplicate name")
    @pytest.mark.parametrize(
        "name",
        ["Claims.docx", "./Claims.docx", ".//Claims.docx", "manifest.json"],
    )
    def test_has_two_files_with_one_path(self, name):
        content = _with_another(guide_bundles.bundle(guide_bundles.guide()), name)

        assert _problems(content) == [(CODES.INVALID_ZIP, None)]

    def test_has_a_file_name_that_is_not_utf_8(self):
        content = _with_another(guide_bundles.bundle(guide_bundles.guide()), "é.txt")
        malformed = content.replace("é.txt".encode(), b"\xff\xfe.txt")

        assert _problems(malformed) == [(CODES.INVALID_ZIP, None)]

    def test_has_a_document_whose_own_header_is_not_utf_8(self):
        name = "é.docx"
        content = guide_bundles.bundle(guide_bundles.guide(name))
        header = content.index(b"PK\x03\x04", 1)
        malformed = content[:header] + content[header:].replace(
            name.encode(), b"\xff\xfe.docx", 1
        )

        assert _problems(malformed) == [(CODES.FILE_UNREADABLE, name)]

    def test_has_a_damaged_document(self):
        document = b"a document to damage" * 10
        content = guide_bundles.zipped(
            {"manifest.json": guide_bundles.manifest(guide_bundles.guide())}
        )
        buffer = io.BytesIO(content)
        with zipfile.ZipFile(buffer, "a") as archive:
            archive.writestr("Claims.docx", document)
        damaged = buffer.getvalue().replace(document, document.swapcase())

        assert _problems(damaged) == [(CODES.FILE_UNREADABLE, "Claims.docx")]

    @pytest.mark.parametrize("method", METHODS)
    def test_has_damaged_data_however_it_is_compressed(self, method):
        document = _with_damaged_data("Claims.docx", method)
        listing = _with_damaged_data("manifest.json", method)

        assert _problems(document) == [(CODES.FILE_UNREADABLE, "Claims.docx")]
        assert _problems(listing) == [(CODES.INVALID_MANIFEST, None)]

    def test_puts_its_files_before_its_own_start(self):
        content = bytearray(guide_bundles.bundle(guide_bundles.guide()))
        field = content.rindex(b"PK\x05\x06") + 16
        [offset] = struct.unpack_from("<L", content, field)
        struct.pack_into("<L", content, field, offset + 40)

        assert _problems(bytes(content)) == [(CODES.INVALID_MANIFEST, None)]

    def test_says_what_is_wrong_with_the_documents_of_refused_guides(self):
        content = guide_bundles.zipped(
            {
                "manifest.json": guide_bundles.manifest(
                    guide_bundles.guide("Missing.docx", owner=""),
                    guide_bundles.guide("Claims.docx", owner="", sha256="0" * 64),
                    guide_bundles.guide("Claims.docx"),
                ),
                "Claims.docx": b"document",
            }
        )

        assert _problems(content) == [
            (CODES.INVALID_DETAILS, "Missing.docx"),
            (CODES.INVALID_DETAILS, "Claims.docx"),
            (CODES.FILE_MISSING, "Missing.docx"),
            (CODES.INVALID_DETAILS, "Claims.docx"),
            (CODES.DUPLICATE_GUIDE, "Claims.docx"),
        ]

    def test_shortens_the_long_path_of_a_document_not_listed(self):
        path = f"{'x' * 1000}.docx"
        content = guide_bundles.zipped(
            {
                "Guides/manifest.json": guide_bundles.manifest(guide_bundles.guide()),
                "Guides/Claims.docx": b"document",
                f"Guides/{path}": b"document",
                path: b"document",
            }
        )

        assert _problems(content) == [
            (CODES.FILE_NOT_LISTED, f"{'x' * 199}…"),
            (CODES.FILE_NOT_LISTED, f"{'x' * 199}…"),
        ]

    def test_shortens_a_long_file_name_in_its_problems(self):
        listing = guide_bundles.manifest(guide_bundles.guide(f"{'x' * 1000}.docx"))
        content = guide_bundles.zipped({"manifest.json": listing})

        assert _problems(content) == [
            (CODES.INVALID_DETAILS, f"{'x' * 199}…"),
            (CODES.FILE_MISSING, f"{'x' * 199}…"),
        ]

    def test_has_a_damaged_manifest(self):
        listing = guide_bundles.manifest(guide_bundles.guide())
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("manifest.json", listing)
        damaged = buffer.getvalue().replace(listing, listing.swapcase())

        assert _problems(damaged) == [(CODES.INVALID_MANIFEST, None)]

    @pytest.mark.parametrize(
        ("limit", "value"),
        [
            ("MAX_FILES", 1),
            ("MAX_FILE_BYTES", 10),
            ("MAX_UNPACKED_BYTES", 10),
        ],
    )
    def test_is_too_large(self, mocker, limit, value):
        mocker.patch.object(bundle, limit, value)

        assert _problems(guide_bundles.bundle(guide_bundles.guide())) == [
            (CODES.INVALID_ZIP, None)
        ]

    def test_has_too_large_a_manifest(self, mocker):
        mocker.patch.object(bundle, "MAX_MANIFEST_BYTES", 10)

        assert _problems(guide_bundles.bundle(guide_bundles.guide())) == [
            (CODES.INVALID_MANIFEST, None)
        ]
