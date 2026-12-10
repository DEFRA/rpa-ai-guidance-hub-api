# Scripts

> Note: may want to migrate the existing scripts here to validate driving the
rpa-ai-guidance hub backend.

- `parse_docx.py` - parse a `.docx` into a directory laid out exactly the
  way `app.guidance.service.convert` lays out its S3 bucket (nothing is
  uploaded - copy the directory to S3 yourself, e.g. with `aws s3 sync`). See
  [`docs/guidance-document-storage.md`](../docs/guidance-document-storage.md)
  for that layout.
- `audit_docx.py` - report what the guidance parser loses when it renders a
  `.docx` as Markdown.
- `export_openapi.py` - write the app's OpenAPI document to `docs/openapi.json`
  (`uv run task openapi`), or with `--check` fail if the committed file is stale
  (`uv run task openapi-check`, part of `uv run task test`).
- `check_raises.py` - fail if a `pytest.raises` block makes more than one call,
  so that only the call under test can raise (run by `uv run task lint`).
- `build_payload.sh` - build `dist/manage-guide-data.sh`: one self-extracting shell
  script holding the scripts run in the CDP Terminal (`remove_guide.sh` and
  `remove_guide.js`), to upload through the Terminal's Files tab. There,
  `bash manage-guide-data.sh` checks it, extracts the scripts into the current
  folder, and says how to run each.
- `remove_guide.sh` - in the CDP Terminal, remove a guide and everything that refers
  to it (search entries, files, records, and users' pins, case bookmarks and recently
  opened entries): `./remove_guide.sh [--dry-run] <address of the guide's page>`. It
  says what it will remove and asks for the environment's name first. It waits until
  search no longer finds the guide before it removes the files and records. It runs
  `remove_guide.js` with `mongosh` for the records.
