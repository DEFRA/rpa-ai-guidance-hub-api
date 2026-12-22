"""Converts an upload and saves the document it becomes, off the API's queue.

A document with many pictures takes one write per picture, so the request that starts
a save does not wait for it. The caller follows the save on the file's staging record.

SQS may deliver a message more than once, so each delivery keeps what an earlier one
wrote. A message whose last delivery fails goes to the dead-letter queue, so that
failure is recorded on the staging record first.

Search accepts a version before it indexes it: the hub and search agree in the end,
not at once. Of two new versions that replace the same version, the one written second
fails: the guide changed after its maintainer chose what to replace.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import logging
import time
from typing import TYPE_CHECKING, Any, Protocol

import anyio.from_thread
import fastapi.concurrency
import pydantic

from app.common import metrics, tracing
from app.guidance import (
    guide_links,
    ids,
    models,
    records,
    schemas,
    section_ids,
    service,
)
from app.guidance.documents.staging import models as staging_models
from app.guidance.documents.staging import upload_metrics
from app.guidance.parsing import errors
from app.search import search_service

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    import pymongo.asynchronous.database

    from app.background import sqs
    from app.guidance.documents.staging import store as staging_store
    from app.guidance.parsing import problems as parse_problems

logger = logging.getLogger(__name__)

# What converting an upload, or giving its version to search, raises that retrying
# cannot fix, and the code each is recorded with. A DocumentParseError carries its own.
_SAVE_CODES: dict[type[Exception], staging_models.ProcessingErrorCode] = {
    service.SourceRefusedError: staging_models.ProcessingErrorCode.SOURCE_REFUSED,
    service.SourceMissingError: staging_models.ProcessingErrorCode.SOURCE_MISSING,
    records.MisfiledVersionError: staging_models.ProcessingErrorCode.MISFILED_VERSION,
    records.OvertakenVersionError: staging_models.ProcessingErrorCode.OVERTAKEN_VERSION,
    section_ids.ContentMissingError: staging_models.ProcessingErrorCode.CONTENT_MISSING,
    search_service.IndexRefusedError: staging_models.ProcessingErrorCode.INDEX_REFUSED,
}

_UNFIXABLE: tuple[type[Exception], ...] = (errors.DocumentParseError, *_SAVE_CODES)


# Metrics. Dimensions have a few fixed values each: never an id, a title or a message.
# How long a conversion took, of those that converted: by `Size`.
DURATION_METRIC = "ConversionDuration"
# How long each stage of a conversion took, by `Stage`.
STAGE_DURATION_METRIC = "ConversionStageDuration"
SAVED_METRIC = "ConversionSaved"
# By `Outcome`: `retrying`, `final` or `unfixable` (see `_work`).
FAILED_METRIC = "ConversionFailed"

STAGE_RECORD = "record"
STAGE_INDEX = "index"

# A picture is a write of its own, so a document's size is its pictures'. Where the
# bounds fall is a guess, to be moved to where real guides divide.
_SMALL_MAX_IMAGES = 10
_MEDIUM_MAX_IMAGES = 50


def size_of(images: int) -> str:
    if images <= _SMALL_MAX_IMAGES:
        return "small"
    return "medium" if images <= _MEDIUM_MAX_IMAGES else "large"


def _count_failure(outcome: str) -> None:
    metrics.counter(FAILED_METRIC, 1, {"Outcome": outcome})


def _save_code(unfixable: Exception) -> staging_models.ProcessingErrorCode:
    if isinstance(unfixable, errors.DocumentParseError):
        return staging_models.ProcessingErrorCode(unfixable.code.value)

    return next(
        code for kind, code in _SAVE_CODES.items() if isinstance(unfixable, kind)
    )


@dataclasses.dataclass
class _Attempt:
    """What one delivery did, for its metrics: how long each stage it ran in this
    process took, and what it converted, if it did. A delivery that finds the version
    recorded by an earlier one converts nothing."""

    stage_millis: dict[str, float] = dataclasses.field(default_factory=dict)
    converted: models.StoredDocument | None = None

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Time what is done inside, added to the stage's time if it is run again."""
        started = time.perf_counter()
        try:
            yield
        finally:
            self.stage_millis[name] = self.stage_millis.get(name, 0) + (
                (time.perf_counter() - started) * 1000
            )

    def count_saved(self, started: float) -> None:
        # Measured first, so the time taken sending metrics is not counted in it.
        elapsed = (time.perf_counter() - started) * 1000

        metrics.counter(SAVED_METRIC)

        if self.converted is None:
            return

        stages = {**self.converted.stage_millis, **self.stage_millis}
        for name, milliseconds in stages.items():
            metrics.millis(STAGE_DURATION_METRIC, milliseconds, {"Stage": name})

        metrics.millis(
            DURATION_METRIC, elapsed, {"Size": size_of(self.converted.images)}
        )


# The finest time Mongo keeps.
_TICK = dt.timedelta(milliseconds=1)


def _saved_at(before: models.Version | None) -> dt.datetime:
    """The time a version is saved at: now, but always after the version it follows,
    to Mongo's millisecond, as the newest by time is the guide's latest. A version saved
    since this one's conversion began can hold a later time than now."""
    now = dt.datetime.now(tz=dt.UTC)
    if before is None:
        return now
    # Mongo gives a time back in UTC without its zone.
    followed = before.created_at.replace(tzinfo=before.created_at.tzinfo or dt.UTC)
    return max(now, followed + _TICK)


class SearchIndex(Protocol):
    """Where each saved version goes, to be indexed as its guide's latest."""

    async def index(
        self, version: models.Version, metadata: Mapping[str, Any]
    ) -> None: ...


class ConversionJob(pydantic.BaseModel):
    """One upload to convert and save: everything the work needs, so nothing has to be
    asked of the request that started it, which has been answered by the time it runs."""

    file_id: ids.FileId
    source_url: str
    document_id: ids.DocumentId
    version_id: ids.VersionId
    request: schemas.NewDocument
    # The version this one replaces: None for a guide's first.
    follows: ids.VersionId | None = None
    # The request's trace id, so that the work, and what it asks of search, is traced
    # with it. None for a request that had none.
    trace_id: str | None = None


class ConversionSubmitter(Protocol):
    """Takes a job to be run, and returns before it has run."""

    async def submit(self, job: ConversionJob) -> None: ...


class QueueSubmitter:
    """Sends each job to the queue, as the JSON `ConversionHandler` reads back."""

    def __init__(self, queue: sqs.SqsQueue) -> None:
        self._queue = queue

    async def submit(self, job: ConversionJob) -> None:
        await self._queue.send(job.model_dump_json(by_alias=True))


class ConversionHandler:
    """Runs one job, for the consumer: see the module docstring."""

    def __init__(
        self,
        database: pymongo.asynchronous.database.AsyncDatabase,
        staging: staging_store.StagingStore,
        guidance: service.GuidanceService,
        search: SearchIndex,
        *,
        s3_client: Any,
    ) -> None:
        self._database = database
        self._staging = staging
        self._guidance = guidance
        self._search = search
        # Where each version's content is read from: the version before's, to carry its
        # sections' ids, and the version's own, to keep its links.
        self._s3 = s3_client

    async def __call__(self, body: str, *, last_delivery: bool) -> None:
        job = ConversionJob.model_validate_json(body)
        # Reset after, as the consumer's loop works other jobs in this context.
        traced = tracing.ctx_trace_id.set(job.trace_id or "")
        try:
            await self._work(job, last_delivery=last_delivery)
        finally:
            tracing.ctx_trace_id.reset(traced)

    async def _work(self, job: ConversionJob, *, last_delivery: bool) -> None:
        started = time.perf_counter()
        attempt = _Attempt()

        try:
            document, version = await self._save(job, attempt)
            with attempt.stage(STAGE_RECORD):
                await guide_links.keep_stored(self._database, version, self._s3)
            with attempt.stage(STAGE_INDEX):
                await self._give_to_search(job, document)
            await self._staging.promote(job.file_id)

        except _UNFIXABLE as unfixable:
            logger.warning("Could not save file %s: %s", job.file_id, unfixable)
            # Counted first, so it is counted even when MongoDB is down.
            _count_failure("unfixable")

            problems: tuple[parse_problems.Problem, ...] = ()
            if isinstance(unfixable, errors.UnsupportedContentError):
                problems = unfixable.problems

            for problem in problems:
                upload_metrics.problem(problem, upload_metrics.Stage.CONVERSION)

            await self._staging.fail_saving(
                job.file_id, str(unfixable), _save_code(unfixable), problems
            )

        except Exception as failure:
            _count_failure("final" if last_delivery else "retrying")

            if last_delivery:
                await self._staging.fail_saving(
                    job.file_id,
                    str(failure),
                    staging_models.ProcessingErrorCode.UNEXPECTED,
                )

            raise

        else:
            attempt.count_saved(started)

    async def _save(
        self, job: ConversionJob, attempt: _Attempt
    ) -> tuple[models.Document, models.Version]:
        """Convert the upload and record its version, unless an earlier delivery did,
        then its document, unless that is there already: the document and the version,
        as they are recorded.

        Bottom up. The version is recorded only once its content is wholly stored, and
        the document last: until it exists nothing can reach the version, and once it
        does everything beneath it is there.
        """
        with attempt.stage(STAGE_RECORD):
            version = await records.find_version(
                self._database, job.document_id, job.version_id
            )
        if version is None:
            version = await self._converted(job, attempt)
        with attempt.stage(STAGE_RECORD):
            document = await records.create(
                self._database,
                job.request.document_for(job.document_id, version.created_at),
            )
        return document, version

    async def _converted(self, job: ConversionJob, attempt: _Attempt) -> models.Version:
        """Convert the upload, and record the version it makes, with its sections' ids
        where there is a version before to carry them from.

        Converting is done in a worker thread, because parsing and the object store
        calls block.
        """
        stored = await fastapi.concurrency.run_in_threadpool(
            self._guidance.convert,
            job.source_url,
            document_id=job.document_id,
            version_id=job.version_id,
            on_progress=self._reporting_on(job.file_id),
        )
        attempt.converted = stored
        logger.info(
            "Converted file %s into document %s version %s: %d sections, %d images",
            job.file_id,
            stored.document_id,
            stored.version_id,
            stored.sections,
            stored.images,
        )

        with attempt.stage(STAGE_RECORD):
            before = await self._replaced(job)
            made = job.request.version_for(stored, _saved_at(before))
            if before is not None:
                made = dataclasses.replace(
                    made,
                    sections=await section_ids.of_new_version(
                        self._database, before, stored.content, self._s3
                    ),
                    follows=before.id,
                )
            return await records.create_version(self._database, made)

    async def _replaced(self, job: ConversionJob) -> models.Version | None:
        """The version `job` replaces, as it is recorded: None for a guide's first."""
        if job.follows is None:
            return None
        replaced = await records.find_version(
            self._database, job.document_id, job.follows
        )
        if replaced is None:
            message = f"Version {job.follows}, which {job.version_id} replaces, is gone"
            raise LookupError(message)
        return replaced

    async def _give_to_search(
        self, job: ConversionJob, document: models.Document
    ) -> None:
        """Give search the version as it was recorded, with its details as they are
        answered: what the hub keeps, not what a later request asked. A version saved
        before versions kept their own details has its document's. Read back, so that a
        delivery after one that saved the version but could not give it to search gives
        it all the same."""
        [version] = [
            version
            for version in await records.versions_of(self._database, document.id)
            if version.id == job.version_id
        ]
        await self._search.index(version, models.search_details(document, version))

    def _reporting_on(self, file_id: ids.FileId) -> Callable[[int, int], None]:
        """Tells the staging record each step of the save, from the worker thread.

        Best effort: progress is only for following the save, and no reason to lose it.
        """

        def on_progress(completed: int, total: int) -> None:
            try:
                anyio.from_thread.run(
                    self._staging.record_save_progress, file_id, completed, total
                )
            except Exception:
                logger.warning(
                    "Could not record step %d of %d of saving file %s",
                    completed,
                    total,
                    file_id,
                    exc_info=True,
                )

        return on_progress
