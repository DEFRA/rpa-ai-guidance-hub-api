"""Removing a guide with `scripts/remove_guide.sh`, given the address of its page, as a
developer does in the CDP Terminal. `mongosh`, `curl` and `aws` are stand-ins that
record how they were called; `remove_guide.js` has tests of its own.

All fixture text is invented.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest

BASH = str(shutil.which("bash"))
SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "remove_guide.sh"
GUIDE = "01a22c25-6e35-728f-bc70-00594e95b8c3"
FIRST = "01a22c25-0000-7000-8000-000000000001"
SECOND = "01a22c25-0000-7000-8000-000000000002"
ADDRESS = f"https://rpa-ai-guidance-hub-ui.dev.cdp-int.defra.cloud/guides/{GUIDE}"
MONGO_URI = (
    "mongodb://protected-mongo-01.dev.protected.cdp:27017,"
    "protected-mongo-02.dev.protected.cdp:27017/rpa-ai-guidance-hub-api?tls=true"
)
FOLDER = f"s3://example-managed-docs/{GUIDE}/"
COUNTS = {
    "versions": 2,
    "guideLinks": 1,
    "linkChoices": 1,
    "pins": 3,
    "bookmarks": 1,
    "recentlyOpened": 2,
}
PLAN = {
    "found": True,
    "guideId": GUIDE,
    "title": "Claims guide",
    "versionIds": [FIRST, SECOND],
    "folders": [FOLDER],
    "counts": COUNTS,
}
REPORT = {"found": True, "guideId": GUIDE, "removed": {**COUNTS, "guides": 1}}
STAND_IN = """#!/usr/bin/env bash
called="$(basename "$0") $*"
echo "${called//$'\\n'/ }" >>"$CALLS"
case "$(basename "$0") $*" in
  *'mode = "plan"'*)
    planned=$(grep -c 'mode = "plan"' "$CALLS")
    if [[ -f $PLAN.$planned ]]; then cat "$PLAN.$planned"; else cat "$PLAN"; fi ;;
  *'mode = "remove"'*) cat "$REPORT" ;;
  *'/matches'*)
    asked=$(grep -c '/matches' "$CALLS")
    answer=$(sed -n "${asked}p" "$ANSWERS")
    printf '%s' "${answer:-$(tail -n 1 "$ANSWERS")}" ;;
esac
fail="FAIL_$(basename "$0" | tr a-z A-Z)"
exit "${!fail:-0}"
"""


class Terminal:
    """A CDP Terminal in dev: the stand-ins first on the path, and what they were
    asked to do."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.calls = tmp_path / "calls"
        self.calls.touch()
        tools = tmp_path / "tools"
        tools.mkdir()
        for name in ("mongosh", "curl", "aws"):
            tool = tools / name
            tool.write_text(STAND_IN)
            tool.chmod(0o755)
        self.plan = tmp_path / "plan.json"
        self.plan.write_text(json.dumps(PLAN))
        self.report = tmp_path / "report.json"
        self.report.write_text(json.dumps(REPORT))
        self.home = tmp_path / "home"
        self.answers = tmp_path / "answers"
        self.search_answers("404")
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "PLAN": str(self.plan),
            "REPORT": str(self.report),
            "MONGO_URI": MONGO_URI,
            "ANSWERS": str(self.answers),
            "SEARCH_PAUSE": "0",
            "HOME": str(self.home),
        }

    def search_answers(self, *statuses: str) -> None:
        """What search answers when asked whether it still has the guide, in turn;
        the last one again after that."""
        self.answers.write_text("\n".join(statuses) + "\n")

    def run(self, *args: str, typed: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - the commands are the test's own
            [BASH, str(SCRIPT), *args],
            input=typed,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def tools_called(self) -> list[str]:
        return [line.split(" ")[0] for line in self.calls.read_text().splitlines()]

    def calls_to(self, tool: str) -> list[str]:
        return [
            line.removeprefix(f"{tool} ")
            for line in self.calls.read_text().splitlines()
            if line.startswith(f"{tool} ")
        ]


@pytest.fixture
def terminal(tmp_path) -> Terminal:
    return Terminal(tmp_path)


class TestTheAddress:
    @pytest.mark.parametrize(
        "address",
        [ADDRESS, GUIDE],
    )
    def test_the_guide_id_is_read_from_the_address(self, terminal, address):
        terminal.run("--dry-run", address)

        assert f'const guideId = "{GUIDE}"' in terminal.calls_to("mongosh")[0]

    @pytest.mark.parametrize(
        "address",
        [
            "https://rpa-ai-guidance-hub-ui.dev.cdp-int.defra.cloud/hub",
            "https://rpa-ai-guidance-hub-ui.dev.cdp-int.defra.cloud/guides/",
            "https://rpa-ai-guidance-hub-ui.dev.cdp-int.defra.cloud/guides/not-a-guide",
            f"https://rpa-ai-guidance-hub-ui.dev.cdp-int.defra.cloud/guides/{GUIDE}x",
            f'https://example.com/guides/{GUIDE}"; db.dropDatabase(); "',
            "",
        ],
    )
    def test_an_address_with_no_guide_id_is_refused_and_nothing_is_run(
        self, terminal, address
    ):
        refused = terminal.run(address)

        assert (refused.returncode, terminal.tools_called()) == (1, [])
        assert "is not the address of a guide's page" in refused.stderr

    @pytest.mark.parametrize(
        "address",
        [
            ADDRESS.replace(".dev.", ".test."),
            ADDRESS.replace(".dev.", ".test.").replace(".cloud/", ".cloud:443/"),
            ADDRESS.replace(".dev.", ".test.").replace("https://", "https://someone@"),
            ADDRESS.replace(".dev.", ".test.").replace(".cloud/", ".cloud./"),
            ADDRESS.replace(".dev.", ".TEST.").upper().replace(GUIDE.upper(), GUIDE),
        ],
        ids=["plain", "with-a-port", "with-a-user", "with-a-final-dot", "upper-case"],
    )
    def test_an_address_in_another_environment_is_refused(self, terminal, address):
        refused = terminal.run(address)

        assert (refused.returncode, terminal.tools_called()) == (1, [])
        assert "is in test, but this Terminal is in dev" in refused.stderr

    def test_no_address_shows_how_to_use_it(self, terminal):
        refused = terminal.run()

        assert (refused.returncode, terminal.tools_called()) == (2, [])
        assert "remove_guide.sh [--dry-run] <address of the guide's page>" in (
            refused.stderr
        )


class TestOutsideTheTerminal:
    def test_with_no_mongo_uri_it_says_where_to_run_it(self, terminal):
        del terminal.env["MONGO_URI"]

        refused = terminal.run(ADDRESS)

        assert (refused.returncode, terminal.tools_called()) == (1, [])
        assert "Run this in a CDP Terminal" in refused.stderr


class TestMongosh:
    """The Terminal's `~/.mongoshrc.js` connects `mongosh` to the service's database,
    but `mongosh` reads it only when it starts interactively."""

    def test_it_connects_as_the_terminals_mongosh_does_then_runs_the_script(
        self, terminal
    ):
        terminal.run("--dry-run", ADDRESS)

        assert terminal.calls_to("mongosh")[0].startswith(
            f'--quiet --eval load("{terminal.home}/.mongoshrc.js"); '
            f'const guideId = "{GUIDE}", mode = "plan", planned = null; '
            "// Remove a guide, and everything in MongoDB that refers to it"
        )


class TestDryRun:
    def test_it_says_what_it_would_remove_and_removes_nothing(self, terminal):
        planned = terminal.run("--dry-run", ADDRESS)

        assert (planned.returncode, terminal.tools_called()) == (0, ["mongosh"])
        assert planned.stdout.splitlines() == [
            'Remove "Claims guide" from dev:',
            "  2 versions, with their files and search entries",
            "  1 link choice",
            "  3 pins, 1 case bookmark and 2 recently opened",
            "Dry run: nothing was removed.",
        ]

    def test_a_guide_with_one_version_has_its_files_and_search_entries(self, terminal):
        terminal.plan.write_text(
            json.dumps({**PLAN, "counts": {**COUNTS, "versions": 1}})
        )

        planned = terminal.run("--dry-run", ADDRESS)

        assert planned.stdout.splitlines()[1] == (
            "  1 version, with its files and search entries"
        )


class TestNotFound:
    def test_a_guide_the_hub_does_not_have_is_reported_and_nothing_is_removed(
        self, terminal
    ):
        terminal.plan.write_text(json.dumps({"found": False, "guideId": GUIDE}))

        result = terminal.run(ADDRESS)

        assert (result.returncode, terminal.tools_called()) == (0, ["mongosh"])
        assert f"dev has no guide {GUIDE}. Nothing to remove." in result.stdout


class TestConfirm:
    def test_anything_but_the_environment_name_removes_nothing(self, terminal):
        stopped = terminal.run(ADDRESS, typed="yes\n")

        assert (stopped.returncode, terminal.tools_called()) == (1, ["mongosh"])
        assert "Nothing was removed." in stopped.stdout

    def test_it_asks_for_the_environment_name(self, terminal):
        stopped = terminal.run(ADDRESS)

        assert "Type dev to remove it: " in stopped.stdout


class TestRemove:
    def test_each_version_is_removed_from_search_then_the_files_then_the_records(
        self, terminal
    ):
        removed = terminal.run(ADDRESS, typed="dev\n")

        assert removed.returncode == 0, removed.stderr
        assert terminal.tools_called() == [
            "mongosh",
            "curl",
            "curl",
            "curl",
            "mongosh",
            "aws",
            "mongosh",
        ]
        search = "https://rpa-ai-guidance-hub-search.dev.cdp-int.defra.cloud"
        assert terminal.calls_to("curl") == [
            f"-fsS --max-time 10 -o /dev/null -X DELETE {search}/documents/{GUIDE}/versions/{FIRST}",
            f"-fsS --max-time 10 -o /dev/null -X DELETE {search}/documents/{GUIDE}/versions/{SECOND}",
            f"-sS --max-time 10 -o /dev/null -w %{{http_code}} {search}/v1/documents/{GUIDE}/matches?q=guide",
        ]
        assert terminal.calls_to("aws") == [f"s3 rm --recursive --quiet {FOLDER}"]
        assert 'mode = "remove"' in terminal.calls_to("mongosh")[2]

    def test_it_reports_what_it_removed(self, terminal):
        removed = terminal.run(ADDRESS, typed="dev\n")

        assert removed.stdout.splitlines()[-1] == 'Removed "Claims guide" from dev.'

    def test_every_request_to_search_has_a_time_limit(self, terminal):
        terminal.search_answers("200", "404")

        terminal.run(ADDRESS, typed="dev\n")

        asked = terminal.calls_to("curl")
        assert [call for call in asked if "--max-time 10" not in call] == []

    def test_the_records_go_only_if_its_versions_are_still_those_planned(
        self, terminal
    ):
        terminal.run(ADDRESS, typed="dev\n")

        assert f'planned = ["{FIRST}","{SECOND}"]' in terminal.calls_to("mongosh")[2]

    def test_a_version_saved_before_the_files_go_stops_it_before_them(self, terminal):
        third = "01a22c25-0000-7000-8000-000000000003"
        terminal.plan.with_suffix(".json.2").write_text(
            json.dumps({**PLAN, "versionIds": [FIRST, SECOND, third]})
        )

        stopped = terminal.run(ADDRESS, typed="dev\n")

        assert (stopped.returncode, "aws" in terminal.tools_called()) == (1, False)
        assert "saved a version of the guide while it was being removed" in (
            stopped.stderr
        )

    def test_a_version_saved_during_the_removal_is_reported(self, terminal):
        terminal.report.write_text(
            json.dumps({"found": True, "guideId": GUIDE, "changed": True})
        )

        stopped = terminal.run(ADDRESS, typed="dev\n")

        assert stopped.returncode == 1
        assert "saved a version of the guide while it was being removed" in (
            stopped.stderr
        )

    def test_when_search_fails_it_stops_before_the_files_and_records(self, terminal):
        terminal.env["FAIL_CURL"] = "22"

        stopped = terminal.run(ADDRESS, typed="dev\n")

        assert (stopped.returncode, terminal.tools_called()) == (1, ["mongosh", "curl"])
        assert "Run it again" in stopped.stderr

    def test_it_waits_until_search_no_longer_has_a_published_version(self, terminal):
        terminal.search_answers("200", "000", "404")

        removed = terminal.run(ADDRESS, typed="dev\n")

        assert terminal.tools_called()[1:] == [
            "curl",
            "curl",
            "curl",
            "curl",
            "curl",
            "mongosh",
            "aws",
            "mongosh",
        ]
        assert "Search no longer has it." in removed.stdout

    def test_when_search_still_has_it_it_stops_before_the_files_and_records(
        self, terminal
    ):
        terminal.search_answers("200")
        terminal.env["SEARCH_CHECKS"] = "3"

        stopped = terminal.run(ADDRESS, typed="dev\n")

        assert (stopped.returncode, terminal.tools_called()) == (
            1,
            ["mongosh", "curl", "curl", "curl", "curl", "curl"],
        )
        assert "Search still has it. Run it again" in stopped.stderr
