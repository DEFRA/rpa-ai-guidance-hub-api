"""Building the guide data payload with `scripts/pack_guide_data.sh`: one self-extracting
shell script holding the scripts a developer runs in the CDP Terminal, carried there
through its Files tab."""

from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "scripts"
CARRIED = ("add_guides.sh", "add_guides.js", "remove_guide.sh", "remove_guide.js")
RUN = ["Run: ./add_guides.sh", "Run: ./remove_guide.sh"]
BASH = str(shutil.which("bash"))


def _run(
    *command: str | pathlib.Path, cwd: pathlib.Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the commands are the test's own
        [str(part) for part in command],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repository(tmp_path) -> pathlib.Path:
    """A copy of the repository's scripts, so a build writes nothing in the real one."""
    copy = tmp_path / "repository"
    (copy / "scripts").mkdir(parents=True)
    for name in ("pack_guide_data.sh", *CARRIED):
        shutil.copy2(SCRIPTS / name, copy / "scripts" / name)
    return copy


@pytest.fixture
def payload(repository) -> pathlib.Path:
    built = _run(BASH, "scripts/pack_guide_data.sh", cwd=repository)
    assert (built.returncode, built.stderr) == (0, "")
    return repository / "dist" / "unpack_guide_data.sh"


@pytest.fixture
def terminal(tmp_path) -> pathlib.Path:
    folder = tmp_path / "terminal"
    folder.mkdir()
    return folder


def _contents(folder: pathlib.Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


class TestBuild:
    def test_with_nothing_given_it_builds_dist_guide_data_and_says_so(self, repository):
        built = _run(BASH, "scripts/pack_guide_data.sh", cwd=repository)

        assert (
            built.stdout,
            (repository / "dist" / "unpack_guide_data.sh").is_file(),
        ) == (
            f"Built {repository / 'dist' / 'unpack_guide_data.sh'}\n",
            True,
        )

    def test_it_builds_where_it_is_told(self, repository, tmp_path):
        output = tmp_path / "elsewhere.sh"

        _run(BASH, "scripts/pack_guide_data.sh", output, cwd=repository)

        assert output.is_file()

    def test_the_payload_is_plain_ascii_text(self, payload):
        payload.read_text(encoding="ascii")


class TestExtract:
    def test_it_extracts_the_scripts_unchanged_into_the_current_folder(
        self, payload, terminal
    ):
        extracted = _run(BASH, payload, cwd=terminal)

        assert extracted.returncode == 0, extracted.stderr
        assert _contents(terminal) == {
            name: (SCRIPTS / name).read_bytes() for name in CARRIED
        }

    @pytest.mark.parametrize("mode", [0o755, 0o700], ids=["open", "private"])
    def test_it_leaves_the_folder_it_extracts_into_as_it_was(
        self, payload, terminal, mode
    ):
        terminal.chmod(mode)

        _run(BASH, payload, cwd=terminal)

        assert oct(terminal.stat().st_mode & 0o777) == oct(mode)

    def test_it_extracts_into_the_folder_named(self, payload, terminal):
        _run(BASH, payload, "guide-data", cwd=terminal)

        assert sorted(_contents(terminal / "guide-data")) == sorted(CARRIED)

    def test_it_says_how_to_run_the_script_and_the_script_runs(self, payload, terminal):
        extracted = _run(BASH, payload, cwd=terminal)

        ran = _run("./remove_guide.sh", cwd=terminal)
        assert (extracted.stdout.splitlines()[1:], ran.returncode) == (
            RUN,
            2,
        )

    def test_a_payload_in_the_same_folder_does_not_say_to_run_itself(
        self, payload, terminal
    ):
        uploaded = terminal / payload.name
        uploaded.write_bytes(payload.read_bytes())

        extracted = _run(BASH, uploaded.name, cwd=terminal)

        assert extracted.stdout.splitlines()[1:] == RUN

    def test_a_changed_payload_extracts_nothing_and_says_why(self, payload, terminal):
        lines = payload.read_text().splitlines(keepends=True)
        changed = "B" if lines[-1].startswith("A") else "A"
        lines[-1] = changed + lines[-1][1:]
        payload.write_text("".join(lines))

        extracted = _run(BASH, payload, cwd=terminal)

        assert (extracted.returncode, list(terminal.iterdir())) == (1, [])
        assert "checksum" in extracted.stderr

    def test_it_first_says_when_it_was_built_as_its_second_line_does(
        self, payload, terminal
    ):
        extracted = _run(BASH, payload, cwd=terminal)

        built = payload.read_text().splitlines()[1].removeprefix("# ")
        assert extracted.stdout.splitlines()[0] == built


@pytest.fixture
def guides(tmp_path) -> pathlib.Path:
    """A folder of guides as a developer gathers them: their documents, the
    manifest, and a file Windows left beside a document."""
    folder = tmp_path / "input"
    folder.mkdir()
    (folder / "Claims Guide.docx").write_bytes(b"The text of the claims guide")
    (folder / "Claims Guide.docx:sec.endpointdlp").write_bytes(b"Not a document")
    (folder / "manifest.json").write_text('{"guides": [{"file": "Claims Guide.docx"}]}')
    return folder


class TestGuides:
    def test_it_carries_the_manifest_and_the_documents_it_names(
        self, repository, guides, terminal
    ):
        _run(BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository)

        _run(BASH, repository / "dist" / "unpack_guide_data.sh", cwd=terminal)

        assert _contents(terminal / "guides") == {
            name: (guides / name).read_bytes()
            for name in ("manifest.json", "Claims Guide.docx")
        }

    def test_a_document_the_manifest_names_but_the_folder_lacks_stops_the_build(
        self, repository, guides
    ):
        (guides / "Claims Guide.docx").unlink()

        built = _run(
            BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository
        )

        assert (built.returncode, (repository / "dist").exists()) == (1, False)
        assert f"{guides} has no Claims Guide.docx" in built.stderr

    @pytest.mark.parametrize(
        "manifest", ["{not json", '{"documents": []}'], ids=["not-json", "no-guides"]
    )
    def test_a_manifest_with_no_list_of_guides_stops_the_build(
        self, repository, guides, manifest
    ):
        (guides / "manifest.json").write_text(manifest)

        built = _run(
            BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository
        )

        assert (built.returncode, (repository / "dist").exists()) == (1, False)
        assert f"{guides}/manifest.json has no list of guides" in built.stderr

    def test_a_document_in_a_folder_of_its_own_stops_the_build(
        self, repository, guides
    ):
        (guides / "claims").mkdir()
        (guides / "claims" / "Guide.docx").write_bytes(b"The text of the guide")
        (guides / "manifest.json").write_text(
            '{"guides": [{"file": "claims/Guide.docx"}]}'
        )

        built = _run(
            BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository
        )

        assert (built.returncode, (repository / "dist").exists()) == (1, False)
        assert "claims/Guide.docx is in a folder of its own" in built.stderr

    @pytest.mark.parametrize("mode", [0o755, 0o700], ids=["open", "private"])
    def test_with_guides_it_leaves_the_folder_it_extracts_into_as_it_was(
        self, repository, guides, terminal, mode
    ):
        _run(BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository)
        terminal.chmod(mode)

        _run(BASH, repository / "dist" / "unpack_guide_data.sh", cwd=terminal)

        assert oct(terminal.stat().st_mode & 0o777) == oct(mode)

    def test_with_guides_it_leaves_a_guides_folder_already_there_as_it_was(
        self, repository, guides, terminal
    ):
        _run(BASH, "scripts/pack_guide_data.sh", "--guides", guides, cwd=repository)
        (terminal / "guides").mkdir()
        (terminal / "guides").chmod(0o700)

        _run(BASH, repository / "dist" / "unpack_guide_data.sh", cwd=terminal)

        assert oct((terminal / "guides").stat().st_mode & 0o777) == oct(0o700)

    def test_without_guides_it_carries_none(self, payload, terminal):
        _run(BASH, payload, cwd=terminal)

        assert not (terminal / "guides").exists()
