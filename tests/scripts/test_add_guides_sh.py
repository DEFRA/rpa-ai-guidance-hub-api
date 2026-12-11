"""Loading guides from a manifest with `scripts/add_guides.sh`, as a developer does in
the CDP Terminal. `curl` is a stand-in that answers as cdp-uploader, the hub's API and
search do, and `mongosh` one that answers which links the hub has, and the guide each
came from; both record how they were called. `known_guides.js` has tests of its own.

All fixture text is invented.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Any

import pytest

BASH = str(shutil.which("bash"))
SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "add_guides.sh"
MONGO_URI = (
    "mongodb://protected-mongo-01.dev.protected.cdp:27017,"
    "protected-mongo-02.dev.protected.cdp:27017/rpa-ai-guidance-hub-api?tls=true"
)
API = "https://rpa-ai-guidance-hub-api.dev.cdp-int.defra.cloud"
UPLOADER = "https://cdp-uploader.dev.cdp-int.defra.cloud"
SEARCH = "https://rpa-ai-guidance-hub-search.dev.cdp-int.defra.cloud"
FOLDER = "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims"
CLAIMS_LINK = f"{FOLDER}/Claims%20Guide.docx?d=w0001&csf=1"
PAYMENTS_LINK = f"{FOLDER}/Payments%20Guide.docx?d=w0002&csf=1"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
DEFAULTS = {
    "schemes": ["Countryside Stewardship"],
    "owner": "owner@example.com",
    "goal": "Placeholder",
    "requirements": "Placeholder",
    "systems": ["SITI Agri", "CRM"],
    "audience": ["Processor"],
}

CURL = f"""#!{sys.executable}
'''Answers as cdp-uploader, the hub's API and search do, from what was asked before.
Search has every guide but those in UNINDEXED, until the hub is asked to send them
again, and never those in NEVER_INDEXED.'''
import json, os, pathlib, sys

args = sys.argv[1:]
def after(flag):
    return args[args.index(flag) + 1] if flag in args else None

url = next(arg for arg in args if arg.startswith("http"))
form = after("-F")
method = after("-X") or ("POST" if form else "GET")
calls = pathlib.Path(os.environ["CALLS"])
earlier = [json.loads(line) for line in calls.read_text().splitlines()]
headers = []
for index, arg in enumerate(args[:-1]):
    if arg == "-H":
        given = args[index + 1]
        headers += pathlib.Path(given[1:]).read_text().splitlines() if given.startswith("@") else [given]
call = {{"tool": "curl", "method": method, "url": url, "data": after("--data"), "form": form,
         "headers": headers}}
with calls.open("a") as log:
    log.write(json.dumps(call) + "\\n")

def asked(ending, verb="POST"):
    return [c for c in earlier if c["tool"] == "curl" and c["method"] == verb
            and c["url"].split("?")[0].endswith(ending)]

def fails(step):
    return os.environ.get("FAIL") == step

path = url.split("?")[0]
status, body = 404, {{}}
if path.endswith("/guides/source-link-checks"):
    link = json.loads(call["data"])["link"]
    refused = "refused" in link
    status, body = 200, {{
        "canonicalLink": None if refused else link.split("?")[0].lower(),
        "refusal": "not-a-word-document" if refused else None,
    }}
elif path.endswith("/initiate"):
    number = len(asked("/initiate")) + 1
    status, body = 201, {{"uploadId": f"upload-{{number}}",
                         "uploadUrl": f"http://elsewhere:7337/upload-and-scan/upload-{{number}}"}}
elif "/upload-and-scan/" in path:
    status, body = 302, {{}}
elif "/status/upload-" in path:
    number = path.rsplit("-", 1)[1]
    sent = [c for c in earlier if c.get("url", "").endswith(f"/upload-and-scan/upload-{{number}}")]
    # As curl reads `file=@"<path>";type=…`: the path inside the quotes, unescaped.
    quoted = sent[0]["form"].split('@"', 1)[1].rsplit('";type=', 1)[0]
    path = quoted.replace(chr(92) + '"', '"').replace(chr(92) * 2, chr(92))
    filename = pathlib.Path(path).name
    file = {{"fileId": f"file-{{number}}", "filename": filename,
             "fileStatus": "rejected" if fails("scan") else "complete"}}
    status, body = 200, {{"uploadStatus": "ready", "form": {{"file": file}}}}
elif "/guides/staging/file-" in path:
    file_id = path.rsplit("/", 1)[1]
    saved = any(json.loads(c["data"])["source"]["fileId"] == file_id
                for c in asked("/guides"))
    status, body = 200, {{"fileId": file_id,
                         "parsingStatus": "failed" if fails("parse") else "complete",
                         "parsingError": "The file is not a Word document" if fails("parse") else None}}
    if saved:
        body.update(savingStatus="complete",
                    documentId="guide-" + file_id.rsplit("-", 1)[1])
elif path.endswith("/guides") and method == "POST":
    status, body = 202, {{}}
elif path.endswith("/admin/search-index/rebuild"):
    status, body = 201, {{"status": "started"}}
elif path.endswith("/matches"):
    guide = path.split("/")[-2]
    sent_again = bool(asked("/admin/search-index/rebuild"))
    missing = (guide in os.environ.get("NEVER_INDEXED", "").split(",")
               or (guide in os.environ.get("UNINDEXED", "").split(",") and not sent_again))
    status, body = (404, {{"detail": "No document indexed with this ID"}}) if missing else (200, {{"matches": []}})

output = after("-o")
text = json.dumps(body)
if output:
    pathlib.Path(output).write_text(text)
else:
    sys.stdout.write(text)
if after("-w"):
    sys.stdout.write(str(status))
"""

MONGOSH = """#!/usr/bin/env bash
called="$*"
printf '{"tool": "mongosh", "args": %s}\\n' "$(printf '%s' "${called//$'\\n'/ }" | jq -Rs .)" >>"$CALLS"
# Reads what is typed, as a mongosh run by `docker exec -i` does.
cat >/dev/null
cat "$KNOWN"
"""


AWS = """#!/usr/bin/env bash
# Answers `aws sts get-web-identity-token` with a new token each time, as STS does.
printf '{"tool": "aws", "args": %s}\\n' "$(printf '%s' "$*" | jq -Rs .)" >>"$CALLS"
[[ -z ${FAIL_AWS:-} ]] || exit 254
echo "token-$(grep -c '"tool": "aws"' "$CALLS")"
"""


def _bearer(call: dict[str, Any]) -> str | None:
    """The token a request carried, if any."""
    given = [
        header.removeprefix("Authorization: Bearer ")
        for header in call["headers"]
        if header.startswith("Authorization: Bearer ")
    ]
    return given[0] if given else None


class Terminal:
    """A CDP Terminal in dev, with a folder of guides and their manifest beside the
    script: the stand-ins first on the path, and what they were asked to do."""

    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.calls = tmp_path / "calls"
        self.calls.touch()
        tools = tmp_path / "tools"
        tools.mkdir()
        for name, text in (("curl", CURL), ("mongosh", MONGOSH), ("aws", AWS)):
            tool = tools / name
            tool.write_text(text)
            tool.chmod(0o755)
        self.known = tmp_path / "known.json"
        self.hub_has()
        self.guides = tmp_path / "guides"
        self.guides.mkdir()
        self.manifest = {
            "defaults": DEFAULTS,
            "guides": [
                self.guide("Claims Guide.docx", "1.0", CLAIMS_LINK),
                self.guide(
                    "Payments Guide.docx",
                    "2.0",
                    PAYMENTS_LINK,
                    audience=["Team leader"],
                ),
            ],
        }
        self.write_manifest()
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "KNOWN": str(self.known),
            "MONGO_URI": MONGO_URI,
            "HOME": str(tmp_path / "home"),
            "LOAD_PAUSE": "0",
            "SEARCH_PAUSE": "0",
            "SEARCH_CHECKS": "3",
        }

    def guide(
        self, name: str, version: str, link: str, **details: Any
    ) -> dict[str, Any]:
        document = self.guides / name
        document.write_bytes(f"The text of {name}".encode())
        return {
            "file": name,
            "versionNumber": version,
            "sha256": hashlib.sha256(document.read_bytes()).hexdigest(),
            "sourceLink": link,
            **details,
        }

    def write_manifest(self) -> None:
        (self.guides / "manifest.json").write_text(json.dumps(self.manifest))

    def hub_has(self, *links: str) -> None:
        """The hub has a guide from each link: `held-1` from the first, and so on."""
        self.known.write_text(
            json.dumps(
                {
                    link.split("?")[0].lower(): f"held-{number}"
                    for number, link in enumerate(links, 1)
                }
            )
            + "\n"
        )

    def run(self, *args: str, typed: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - the commands are the test's own
            [BASH, str(SCRIPT), *args, str(self.guides)],
            input=typed,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def calls_made(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def asked(self, ending: str, method: str = "POST") -> list[dict[str, Any]]:
        return [
            call
            for call in self.calls_made()
            if call["tool"] == "curl"
            and call["method"] == method
            and call["url"].split("?")[0].endswith(ending)
        ]

    def guides_saved(self) -> list[dict[str, Any]]:
        return [json.loads(call["data"]) for call in self.asked(f"{API}/guides")]


@pytest.fixture
def terminal(tmp_path) -> Terminal:
    return Terminal(tmp_path)


class TestTheManifestIsCheckedFirst:
    def _refused(self, terminal: Terminal) -> subprocess.CompletedProcess[str]:
        refused = terminal.run(typed="dev\n")
        assert (refused.returncode, terminal.asked("/initiate")) == (1, [])
        assert "Nothing was loaded." in refused.stderr
        return refused

    def test_a_document_changed_since_the_manifest_was_made_is_refused(self, terminal):
        (terminal.guides / "Payments Guide.docx").write_bytes(b"Another text")

        refused = self._refused(terminal)

        assert (
            "Guide 2 (Payments Guide.docx): the document has changed since the "
            "manifest was made." in refused.stderr
        )

    def test_a_document_not_in_the_folder_is_refused(self, terminal):
        (terminal.guides / "Claims Guide.docx").unlink()

        refused = self._refused(terminal)

        assert (
            "Guide 1 (Claims Guide.docx): the document is not in the folder."
            in refused.stderr
        )

    @pytest.mark.parametrize(
        "value",
        [
            "versionNumber",
            "sourceLink",
            "sha256",
            "schemes",
            "owner",
            "goal",
            "requirements",
            "systems",
            "audience",
        ],
    )
    def test_a_guide_with_no_value_for_a_detail_is_refused(self, terminal, value):
        terminal.manifest["guides"][1][value] = None
        if value in DEFAULTS:
            terminal.manifest["guides"][1][value] = []
        terminal.write_manifest()

        refused = self._refused(terminal)

        assert f"Guide 2 (Payments Guide.docx): it has no {value}." in refused.stderr

    @pytest.mark.parametrize(
        ("detail", "value", "problem"),
        [
            ("versionNumber", "1", "its version number is not like 1.0"),
            ("versionNumber", "1.0.2", "its version number is not like 1.0"),
            ("guideTitle", " ", "its title is blank"),
        ],
    )
    def test_a_guide_with_a_value_the_hub_refuses_is_refused(
        self, terminal, detail, value, problem
    ):
        terminal.manifest["guides"][1][detail] = value
        terminal.write_manifest()

        refused = self._refused(terminal)

        assert f"Guide 2 (Payments Guide.docx): {problem}." in refused.stderr

    def test_a_document_named_with_a_backslash_is_checked_by_its_contents(
        self, terminal
    ):
        terminal.manifest["guides"][0] = terminal.guide(
            "Claims\\Guide.docx", "1.0", CLAIMS_LINK
        )
        terminal.write_manifest()

        checked = terminal.run("--dry-run")

        assert "has changed since the manifest was made" not in checked.stderr
        assert checked.returncode == 0, checked.stderr

    def test_a_link_the_hub_does_not_take_is_refused(self, terminal):
        terminal.manifest["guides"][0]["sourceLink"] = f"{FOLDER}/refused"
        terminal.write_manifest()

        refused = self._refused(terminal)

        assert (
            "Guide 1 (Claims Guide.docx): the hub does not take its SharePoint link "
            "(not-a-word-document)." in refused.stderr
        )

    def test_two_guides_with_the_same_link_are_refused(self, terminal):
        terminal.manifest["guides"][1]["sourceLink"] = CLAIMS_LINK.replace(
            "csf=1", "web=1"
        )
        terminal.write_manifest()

        refused = self._refused(terminal)

        assert (
            "Guide 2 (Payments Guide.docx): guide 1 has the same SharePoint link."
            in refused.stderr
        )

    def test_with_no_manifest_it_says_where_it_looked(self, terminal):
        (terminal.guides / "manifest.json").unlink()

        refused = self._refused(terminal)

        assert f"There is no manifest.json in {terminal.guides}." in refused.stderr

    def test_with_no_such_folder_it_names_the_folder_given(self, terminal):
        terminal.guides = terminal.guides.parent / "missing"

        refused = self._refused(terminal)

        assert f"There is no folder {terminal.guides}." in refused.stderr

    def test_a_manifest_that_lists_no_guides_says_so(self, terminal):
        terminal.manifest["guides"] = []
        terminal.write_manifest()

        refused = self._refused(terminal)

        assert "The manifest lists no guides." in refused.stderr
        assert "Guide 1" not in refused.stderr


class TestOutsideTheTerminal:
    def test_with_no_mongo_uri_it_says_where_to_run_it(self, terminal):
        del terminal.env["MONGO_URI"]

        refused = terminal.run()

        assert (refused.returncode, terminal.calls_made()) == (1, [])
        assert "Run this in a CDP Terminal" in refused.stderr


class TestDryRun:
    def test_it_says_what_it_would_load_and_skip_and_loads_nothing(self, terminal):
        terminal.hub_has(PAYMENTS_LINK)

        planned = terminal.run("--dry-run")

        assert (planned.returncode, terminal.asked("/initiate")) == (0, [])
        assert planned.stdout.splitlines() == [
            f"Load guides into dev from {terminal.guides}/manifest.json:",
            "  1 guide to load",
            "  1 guide that dev has already, to skip",
            "Dry run: nothing was loaded.",
        ]


class TestSkip:
    def test_a_guide_the_hub_has_already_is_not_loaded_again(self, terminal):
        terminal.hub_has(CLAIMS_LINK)

        terminal.run(typed="dev\n")

        assert [saved["sourceLink"] for saved in terminal.guides_saved()] == [
            PAYMENTS_LINK
        ]

    def test_when_the_hub_has_every_guide_it_loads_nothing(self, terminal):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)

        result = terminal.run()

        assert (result.returncode, terminal.asked("/initiate")) == (0, [])
        assert "dev has every guide in the manifest. Nothing to load." in result.stdout

    def test_the_hub_is_asked_about_the_links_as_it_keeps_them(self, terminal):
        terminal.run("--dry-run")

        [asked] = [call for call in terminal.calls_made() if call["tool"] == "mongosh"]
        canonical = [
            CLAIMS_LINK.split("?")[0].lower(),
            PAYMENTS_LINK.split("?")[0].lower(),
        ]
        assert asked["args"].startswith(
            f'--quiet --eval load("{terminal.env["HOME"]}/.mongoshrc.js");'
        )
        assert (
            f"const links = {json.dumps(canonical, separators=(',', ':'))};"
            in asked["args"]
        )


class TestConfirm:
    def test_anything_but_the_environment_name_loads_nothing(self, terminal):
        stopped = terminal.run(typed="yes\n")

        assert (stopped.returncode, terminal.asked("/initiate")) == (1, [])
        assert "Type dev to load them: " in stopped.stdout
        assert "Nothing was loaded." in stopped.stdout


class TestLoad:
    def test_each_guide_is_saved_with_the_details_the_manifest_gives(self, terminal):
        loaded = terminal.run(typed="dev\n")

        assert loaded.returncode == 0, loaded.stderr
        metadata = {**DEFAULTS, "schemeYear": 2026}
        assert terminal.guides_saved() == [
            {
                "source": {
                    "uploadId": "upload-1",
                    "fileId": "file-1",
                    "filename": "Claims Guide.docx",
                },
                "metadata": metadata,
                "versionNumber": "1.0",
                "sourceLink": CLAIMS_LINK,
            },
            {
                "source": {
                    "uploadId": "upload-2",
                    "fileId": "file-2",
                    "filename": "Payments Guide.docx",
                },
                "metadata": {**metadata, "audience": ["Team leader"]},
                "versionNumber": "2.0",
                "sourceLink": PAYMENTS_LINK,
            },
        ]

    def test_a_title_the_manifest_gives_is_the_guides_title(self, terminal):
        terminal.manifest["guides"][0]["guideTitle"] = "Claims"
        terminal.write_manifest()

        terminal.run(typed="dev\n")

        assert terminal.guides_saved()[0]["title"] == "Claims"

    def test_each_document_goes_through_the_uploader_to_the_hubs_staging(
        self, terminal
    ):
        terminal.run(typed="dev\n")

        assert [json.loads(call["data"]) for call in terminal.asked("/initiate")][
            0
        ] == {
            "redirect": "/",
            "s3Bucket": "dev-rpa-ai-guidance-hub-source-docs-c63f2",
            "callback": f"{API}/guides/staging/callback",
            "mimeTypes": [DOCX],
        }
        assert [
            (call["url"], call["form"])
            for call in terminal.asked("/upload-and-scan/upload-1")
        ] == [
            (
                f"{UPLOADER}/upload-and-scan/upload-1",
                f'file=@"{terminal.guides}/Claims Guide.docx";type={DOCX}',
            )
        ]

    def test_a_document_named_with_a_comma_or_a_quote_is_sent_as_one_file(
        self, terminal
    ):
        name = 'Claims, "Payments"; and Grants.docx'
        terminal.manifest["guides"][0] = terminal.guide(name, "1.0", CLAIMS_LINK)
        terminal.write_manifest()

        terminal.run(typed="dev\n")

        quoted = name.replace('"', '\\"')
        assert terminal.asked("/upload-and-scan/upload-1")[0]["form"] == (
            f'file=@"{terminal.guides}/{quoted}";type={DOCX}'
        )

    def test_each_request_to_the_hub_has_a_token_of_its_own_and_no_other_has_one(
        self, terminal
    ):
        terminal.run(typed="dev\n")

        sent = [
            (call["url"].startswith(API), _bearer(call))
            for call in terminal.calls_made()
            if call["tool"] == "curl"
        ]
        to_hub = [token for hub, token in sent if hub]
        assert (len(set(to_hub)), None in to_hub) == (len(to_hub), False)
        assert [token for hub, token in sent if not hub] == [None] * (
            len(sent) - len(to_hub)
        )

    def test_with_no_token_to_be_had_it_asks_the_hub_without_one(self, terminal):
        terminal.env["FAIL_AWS"] = "1"

        loaded = terminal.run(typed="dev\n")

        assert loaded.returncode == 0, loaded.stderr
        assert [_bearer(call) for call in terminal.asked("/guides")] == [None, None]

    def test_the_uploader_can_be_told_another_address_to_call_the_hub_back_at(
        self, terminal
    ):
        terminal.env["HUB_API_CALLBACK_BASE_URL"] = "http://hub-api:8085"

        terminal.run("--only", "1", typed="dev\n")

        [initiated] = terminal.asked("/initiate")
        assert json.loads(initiated["data"])["callback"] == (
            "http://hub-api:8085/guides/staging/callback"
        )

    def test_only_the_guide_named_is_loaded(self, terminal):
        terminal.run("--only", "2", typed="dev\n")

        assert [saved["sourceLink"] for saved in terminal.guides_saved()] == [
            PAYMENTS_LINK
        ]

    def test_it_reports_what_it_loaded_and_skipped(self, terminal):
        terminal.hub_has(CLAIMS_LINK)

        loaded = terminal.run(typed="dev\n")

        assert loaded.stdout.splitlines()[-1] == (
            "Loaded 1 guide into dev. Skipped 1 that dev has already."
        )

    @pytest.mark.parametrize(
        ("step", "why"),
        [
            ("scan", "the uploader did not accept it (rejected)"),
            ("parse", "the hub could not read it (The file is not a Word document)"),
        ],
    )
    def test_when_a_guide_fails_it_stops_and_says_to_run_it_again(
        self, terminal, step, why
    ):
        terminal.env["FAIL"] = step

        stopped = terminal.run(typed="dev\n")

        assert (stopped.returncode, terminal.guides_saved()) == (1, [])
        assert (
            f"Could not load guide 1 (Claims Guide.docx): {why}. Run it again to "
            "finish: guides already loaded are skipped." in stopped.stderr
        )


class TestSearch:
    def test_a_guide_the_hub_has_but_search_does_not_is_sent_to_search_again(
        self, terminal
    ):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)
        terminal.env["UNINDEXED"] = "held-2"

        sent = terminal.run(typed="dev\n")

        assert sent.returncode == 0, sent.stderr
        assert [json.loads(call["data"]) for call in terminal.asked("/rebuild")] == [
            {"requestedBy": "add_guides.sh"}
        ]
        assert sent.stdout.splitlines()[-1] == (
            "Sent 1 guide to search again. Search has each guide now."
        )

    def test_search_is_asked_about_each_guide_the_hub_has(self, terminal):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)

        terminal.run()

        assert [call["url"] for call in terminal.asked("/matches", "GET")] == [
            f"{SEARCH}/v1/documents/held-1/matches?q=guide",
            f"{SEARCH}/v1/documents/held-2/matches?q=guide",
        ]

    def test_when_search_has_every_guide_the_hub_has_nothing_is_sent(self, terminal):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)

        result = terminal.run()

        assert (result.returncode, terminal.asked("/rebuild")) == (0, [])
        assert "dev has every guide in the manifest. Nothing to load." in result.stdout

    def test_a_dry_run_says_how_many_search_does_not_have_and_sends_nothing(
        self, terminal
    ):
        terminal.hub_has(CLAIMS_LINK)
        terminal.env["UNINDEXED"] = "held-1"

        planned = terminal.run("--dry-run")

        assert (planned.returncode, terminal.asked("/rebuild")) == (0, [])
        assert planned.stdout.splitlines() == [
            f"Load guides into dev from {terminal.guides}/manifest.json:",
            "  1 guide to load",
            "  1 guide that dev has already, to skip",
            "  1 guide that dev has but search does not, to send to search again",
            "Dry run: nothing was loaded.",
        ]

    def test_nothing_is_sent_to_search_before_the_environment_is_typed(self, terminal):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)
        terminal.env["UNINDEXED"] = "held-1"

        stopped = terminal.run(typed="yes\n")

        assert (stopped.returncode, terminal.asked("/rebuild")) == (1, [])
        assert "Type dev to send them to search: " in stopped.stdout

    def test_when_search_still_does_not_have_a_guide_it_says_so(self, terminal):
        terminal.hub_has(CLAIMS_LINK, PAYMENTS_LINK)
        terminal.env["NEVER_INDEXED"] = "held-1"

        stopped = terminal.run(typed="dev\n")

        assert stopped.returncode == 1
        assert (
            "Search still does not have guide 1 (Claims Guide.docx). Run it again "
            "to send it again." in stopped.stderr
        )

    def test_a_guide_loaded_is_not_done_until_search_has_it(self, terminal):
        terminal.env["NEVER_INDEXED"] = "guide-1"

        stopped = terminal.run(typed="dev\n")

        assert (stopped.returncode, len(terminal.guides_saved())) == (1, 1)
        assert (
            "Could not load guide 1 (Claims Guide.docx): the hub saved it as guide "
            "guide-1, but search does not have it. Run it again to finish: guides "
            "already loaded are skipped." in stopped.stderr
        )
