"""Function tools that the engine runs here.

- `search_documents`: hybrid retrieval over the documents attached to the turn. Automatic.
- `ocr_image`: Tesseract on an attached image. Automatic.
- `generate_image`: qwen-image. Paid; asks once per conversation.
- `generate_video`: wan video, a DashScope background task that the step waits for while
  reporting progress. Paid and slow; asks every time, showing the estimated cost. If the turn
  stops first, or the backend stops, `VideoTasks` follows the task and stores the video with the
  turn (the video result survives a restart).

The work itself is done by `LocalServices`, which main.py implements with the existing document
index, Tesseract and the DashScope SDK; the tests pass fakes. Like tools.py, this module does
not import Pydantic AI.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from .pricing import CURRENCY, image_price, video_estimate
from .text import DEFAULT_LANGUAGE, text
from .tools import Attachment, CostEstimate, Media, Rendered, Source, ToolContext, ToolError, ToolSpec

logger = logging.getLogger(__name__)

MAX_QUOTE = 240
VIDEO_TIMEOUT = 900.0
"""The video step's own timeout; wan videos usually take two to five minutes."""
VIDEO_EXPECTED_SECONDS = 180.0
"""For the progress bar: DashScope reports a task's status, not how far along it is."""
VIDEO_STATUS_RETRIES = 3


@dataclass(frozen=True)
class Passage:
    file_id: str
    filename: str
    text: str
    score: float = 0.0
    page: int | None = None


@dataclass(frozen=True)
class VideoTask:
    task_id: str
    status: str
    """DashScope's task status: PENDING, RUNNING, SUCCEEDED, FAILED, CANCELED or UNKNOWN."""
    uri: str | None = None
    """Where the video was saved, once the task has succeeded."""
    message: str = ''


class LocalServices(Protocol):
    def model(self, module: Literal['image', 'video']) -> str:
        """The model configured for image or video generation."""

    async def search_documents(self, query: str, file_ids: Sequence[str], top_k: int,
                               charge: Callable[[Decimal], None]) -> list[Passage]:
        """The passages most like `query`. What the search costs (embedding requests) goes to `charge`."""

    async def read_text(self, file_id: str) -> str:
        """The text in an uploaded image (OCR)."""

    async def generate_image(self, request: GenerateImage, reference_ids: Sequence[str]) -> list[str]:
        """Generates the images and saves them; returns their URIs."""

    async def submit_video(self, request: GenerateVideo, first_frame_id: str | None) -> str:
        """Starts a video task; returns its task id."""

    async def video_status(self, task_id: str) -> VideoTask:
        """The task's status; once it has succeeded, the video is saved and `uri` set."""


class TaskLog(Protocol):
    """Where background tasks are recorded (storage.AgentLog), so a task outlives the turn."""

    def save_task(self, task_id: str, kind: str, status: str, **fields: Any) -> None: ...


class TaskStore(TaskLog, Protocol):
    """What `VideoTasks` needs from storage.AgentLog."""

    def close_interrupted_turns(self) -> int: ...

    def unsettled_tasks(self, message_id: str | None = None) -> list[dict[str, Any]]: ...

    def finish_task(self, task_id: str, status: str, **fields: Any) -> bool: ...

    def record_cost(self, kind: str, amount: Decimal, **fields: Any) -> None: ...


class SearchDocuments(BaseModel):
    query: str = Field(min_length=1, max_length=500,
                       description='What to look for, in words the documents are likely to use.')
    top_k: int = Field(default=5, ge=1, le=10, description='How many passages to return.')


class ReadImageText(BaseModel):
    file_id: str | None = Field(default=None, max_length=100,
                                description='file_id of one attached image. Omit it to read every attached image.')


class GenerateImage(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000, description='What the image shows, in detail.')
    size: Literal['1024*1024', '768*1152', '1152*768', '960*1280', '1280*960', '720*1280', '1280*720', '1344*576'] = Field(
        default='1024*1024', description='Width*height in pixels.')
    n: int = Field(default=1, ge=1, le=4, description='How many images to generate.')
    negative_prompt: str = Field(default='', max_length=500, description='What the image must not show.')
    reference_file_ids: list[str] = Field(default_factory=list, max_length=3,
                                          description='file_ids of attached images to use as references.')


class GenerateVideo(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000, description='What happens in the video, in detail.')
    resolution: Literal['480P', '720P', '1080P'] = '720P'
    duration: int = Field(default=5, ge=2, le=30, description='Length in seconds.')
    ratio: Literal['16:9', '9:16', '1:1', '4:3', '3:4', '21:9'] = '16:9'
    first_frame_file_id: str | None = Field(default=None, max_length=100,
                                            description='file_id of an attached image to use as the first frame.')
    audio: bool = Field(default=True, description='Generate a soundtrack.')


def local_tools(services: LocalServices, tasks: TaskLog | None = None, *,
                poll_seconds: float = 8.0) -> tuple[ToolSpec, ...]:
    """The local tools, bound to `services`. Video tasks are recorded in `tasks` when given."""

    def attached(context: ToolContext, kind: str, file_id: str | None = None) -> list[Attachment]:
        files = [item for item in context.attachments if item.kind == kind]
        if file_id is None:
            return files
        match = [item for item in files if item.file_id == file_id]
        if not match:
            raise ToolError(text(context.lang, 'file.not_attached', file_id=file_id, kind=text(context.lang, f'kind.{kind}')))
        return match

    def save_task(context: ToolContext, task_id: str, status: str, **fields: Any) -> None:
        if tasks is None:
            return
        try:
            tasks.save_task(task_id, 'video', status, message_id=context.message_id, step_id=context.call_id, **fields)
        except Exception:  # The video matters more than its record.
            logger.exception('Could not record video task %s', task_id)

    async def search_documents(context: ToolContext, args: SearchDocuments) -> list[dict[str, Any]]:
        documents = attached(context, 'document')
        if not documents:
            raise ToolError(text(context.lang, 'documents.missing'))
        urls = {item.file_id: item.url for item in documents}
        passages = await services.search_documents(args.query, [item.file_id for item in documents], args.top_k, context.charge)
        # Each passage is a source of its own: its citation opens the file at its page, on its words.
        return [{'cite': context.cite(Source('document', title=item.filename, url=urls.get(item.file_id), file_id=item.file_id,
                                             page=item.page, quote=_quote(item.text))),
                 'file_id': item.file_id, 'file': item.filename, 'page': item.page, 'text': item.text} for item in passages]

    async def ocr_image(context: ToolContext, args: ReadImageText) -> list[dict[str, Any]]:
        images = attached(context, 'image', args.file_id)
        if not images:
            raise ToolError(text(context.lang, 'ocr.missing'))
        return [{'file_id': item.file_id, 'file': item.filename, 'text': await services.read_text(item.file_id)}
                for item in images]

    async def generate_image(context: ToolContext, args: GenerateImage) -> dict[str, Any]:
        references = [attached(context, 'image', file_id)[0].file_id for file_id in dict.fromkeys(args.reference_file_ids)]
        uris = await services.generate_image(args, references)
        if not uris:
            raise ToolError(text(context.lang, 'image.none'))
        return {'images': uris, 'count': len(uris)}

    async def generate_video(context: ToolContext, args: GenerateVideo) -> dict[str, Any]:
        first_frame = attached(context, 'image', args.first_frame_file_id)[0].file_id if args.first_frame_file_id else None
        task_id = await services.submit_video(args, first_frame)
        save_task(context, task_id, 'PENDING', input=args.model_dump(mode='json'), lang=context.lang)
        await context.progress(0.02, text(context.lang, 'video.queued'))
        started, status, errors = time.monotonic(), 'PENDING', 0
        try:
            while True:
                await asyncio.sleep(poll_seconds)
                try:
                    task = await services.video_status(task_id)
                except Exception as exc:  # A failed status check is retried; the task keeps running.
                    errors += 1
                    if errors >= VIDEO_STATUS_RETRIES:
                        raise ToolError(text(context.lang, 'video.status_error', reason=str(exc) or type(exc).__name__)) from exc
                    continue
                errors = 0
                if task.status != status:
                    status = task.status
                    save_task(context, task_id, status)
                if status == 'SUCCEEDED':
                    if not task.uri:
                        raise ToolError(text(context.lang, 'video.failed'))
                    save_task(context, task_id, status, result={'uri': task.uri})
                    return {'video': task.uri, 'duration': args.duration, 'resolution': args.resolution, 'task_id': task_id}
                if status in ('FAILED', 'CANCELED', 'UNKNOWN'):
                    save_task(context, task_id, status, error=task.message)
                    raise ToolError(task.message or text(context.lang, 'video.failed'))
                elapsed = time.monotonic() - started
                detail = (text(context.lang, 'video.running', seconds=int(elapsed)) if status == 'RUNNING'
                          else text(context.lang, 'video.queued'))
                await context.progress(min(0.95, 0.05 + 0.9 * elapsed / VIDEO_EXPECTED_SECONDS), detail)
        except asyncio.CancelledError:
            # The turn was stopped or the step timed out. DashScope finishes the task anyway; once
            # the turn has ended, VideoTasks follows it and stores the video with the turn.
            save_task(context, task_id, 'ABANDONED')
            raise

    def estimate_image(args: GenerateImage) -> CostEstimate | None:
        price = image_price(services.model('image'))
        return CostEstimate(price * args.n, CURRENCY) if price is not None else None

    def estimate_video(args: GenerateVideo) -> CostEstimate | None:
        amount = video_estimate(services.model('video'), args.resolution, args.duration)
        return CostEstimate(amount, CURRENCY) if amount is not None else None

    return (
        ToolSpec('search_documents', {'zh-CN': '正在检索文档', 'en-US': 'Searching documents'},
                 {'zh-CN': '文档检索', 'en-US': 'Document search'}, risk='local',
                 description=('Search the documents the user attached (PDF, Word, Excel, text). Returns the most relevant '
                              'passages with their file names, PDF page numbers and citation ids. Base the answer on them.'),
                 parameters=SearchDocuments, handler=search_documents, render=_render_documents,
                 timeout=180.0, needs_document=True, cites=True),
        ToolSpec('ocr_image', {'zh-CN': '正在识别图片文字', 'en-US': 'Reading text in the image'},
                 {'zh-CN': '图片文字识别', 'en-US': 'Image text recognition'}, risk='local',
                 description=('Read the text in an attached image with local OCR (Chinese and English). Use it for '
                              'screenshots, scans and photos of documents when the exact text matters.'),
                 parameters=ReadImageText, handler=ocr_image, render=_render_ocr, timeout=120.0, needs_image=True),
        ToolSpec('generate_image', {'zh-CN': '正在生成图片', 'en-US': 'Generating images'},
                 {'zh-CN': '图片生成', 'en-US': 'Image generation'}, risk='paid', approval='once',
                 description=('Generate images from a text description, optionally guided by attached reference images. '
                              'Only when the user asks for a new image. The images are shown to the user '
                              'automatically; do not repeat their addresses.'),
                 parameters=GenerateImage, handler=generate_image, render=_render_images,
                 estimate_cost=estimate_image, timeout=180.0),
        ToolSpec('generate_video', {'zh-CN': '正在生成视频', 'en-US': 'Generating a video'},
                 {'zh-CN': '视频生成', 'en-US': 'Video generation'}, risk='paid', approval='always',
                 description=('Generate a short video from a text description, optionally starting from an attached image. '
                              'Only when the user asks for a video; it takes several minutes and costs more than an image. '
                              'The video is shown to the user automatically; do not repeat its address.'),
                 parameters=GenerateVideo, handler=generate_video, render=_render_video,
                 estimate_cost=estimate_video, timeout=VIDEO_TIMEOUT),
    )


def _quote(passage: str) -> str:
    passage = ' '.join(passage.split())
    return passage if len(passage) <= MAX_QUOTE else passage[: MAX_QUOTE - 1] + '…'


def _render_documents(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    # The handler cited the passages; the step lists those citations.
    summary = text(lang, 'documents.found', count=len(output)) if output else text(lang, 'documents.none')
    return Rendered(summary, output=output)


def _render_ocr(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    count = sum(len(''.join(item['text'].split())) for item in output)
    return Rendered(text(lang, 'ocr.done', count=count) if count else text(lang, 'ocr.none'), output=output)


def _render_images(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    title = _quote(arguments.get('prompt', ''))[:60]
    media = tuple(Media('image', uri=uri, title=title) for uri in output['images'])
    return Rendered(text(lang, 'image.done', count=len(media)), media=media, output=output)


def _render_video(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    title = _quote(arguments.get('prompt', ''))[:60]
    return Rendered(text(lang, 'video.done', seconds=output['duration']),
                    media=(Media('video', uri=output['video'], title=title),), output=output)


# ---------------------------------------------------------------- tasks that outlive their turn
FINAL_VIDEO_STATUSES = frozenset({'SUCCEEDED', 'FAILED', 'CANCELED', 'UNKNOWN'})
MAX_RETRY_SECONDS = 300.0
"""Failed status checks are retried at growing intervals up to this one."""


class VideoTasks:
    """Follows the video tasks whose turn stopped waiting for them, and stores each outcome with its turn.

    A turn that ends early (the page closed, the user stopped it, the step timed out) hands its
    unfinished tasks over through `settle()`. At startup, `resume()` takes over what the previous run
    of the backend left. DashScope keeps a task for 24 hours and then reports it as UNKNOWN, which
    ends it like a failure. Call the methods on the event loop.
    """

    def __init__(self, services: LocalServices, log: TaskStore, *, poll_seconds: float = 8.0) -> None:
        self._services = services
        self._log = log
        self._poll_seconds = poll_seconds
        self._following: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    @property
    def following(self) -> frozenset[str]:
        """The ids of the tasks being checked now."""
        return frozenset(self._following)

    def resume(self) -> int:
        """At startup: stores the turns the backend was running when it stopped as cancelled, and takes
        over their tasks. Returns how many tasks were taken over."""
        self._closed = False
        self._log.close_interrupted_turns()
        return self._take_over(self._log.unsettled_tasks())

    def settle(self, message_id: str) -> int:
        """After a turn has ended: takes over the tasks it stopped waiting for."""
        return self._take_over(self._log.unsettled_tasks(message_id))

    async def close(self) -> None:
        """Stops checking. The tasks stay unsettled in the log, for the next start."""
        self._closed = True
        running = list(self._following.values())
        for job in running:
            job.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    def _take_over(self, tasks: Sequence[Mapping[str, Any]]) -> int:
        count = 0
        for task in tasks:
            if self._closed or task['kind'] != 'video' or task['id'] in self._following:
                continue
            count += 1
            if task['status'] in FINAL_VIDEO_STATUSES:  # It ended just before its turn did.
                result = task.get('result') or {}
                self._deliver(task, VideoTask(task['id'], task['status'], uri=result.get('uri'), message=task.get('error') or ''))
            else:
                self._following[task['id']] = asyncio.get_running_loop().create_task(self._follow(task), name=f'video task {task["id"]}')
        return count

    async def _follow(self, task: Mapping[str, Any]) -> None:
        task_id, status, errors = task['id'], task['status'], 0
        try:
            while True:
                try:
                    found = await self._services.video_status(task_id)
                except Exception as exc:  # Retried; the task keeps running at DashScope.
                    errors += 1
                    if errors == 1:
                        logger.warning('Could not check video task %s, will retry: %s', task_id, exc)
                    await asyncio.sleep(min(self._poll_seconds * 2 ** errors, MAX_RETRY_SECONDS))
                    continue
                errors = 0
                if found.status in FINAL_VIDEO_STATUSES:
                    self._deliver(task, found)
                    return
                if found.status != status:
                    status = found.status
                    self._log.save_task(task_id, 'video', status)
                await asyncio.sleep(self._poll_seconds)
        except Exception:
            logger.exception('Stopped following video task %s', task_id)
        finally:
            self._following.pop(task_id, None)

    def _deliver(self, task: Mapping[str, Any], found: VideoTask) -> None:
        lang, arguments = task.get('lang') or DEFAULT_LANGUAGE, task.get('input') or {}
        if found.status == 'SUCCEEDED' and found.uri:
            output = {'video': found.uri, 'duration': arguments.get('duration'), 'resolution': arguments.get('resolution'),
                      'task_id': task['id']}
            rendered = _render_video(output, arguments, lang)
            if self._log.finish_task(task['id'], 'SUCCEEDED', step_status='completed', summary=rendered.summary,
                                     result={'uri': found.uri}, output=output,
                                     artifacts=[{'kind': media.kind, 'uri': media.uri, 'title': media.title} for media in rendered.media]):
                self._record_cost(task, arguments)
        else:
            reason = found.message or text(lang, 'video.failed')
            self._log.finish_task(task['id'], found.status, step_status='failed', summary=text(lang, 'step.failed', reason=reason),
                                  error=found.message or None)

    def _record_cost(self, task: Mapping[str, Any], arguments: Mapping[str, Any]) -> None:
        """The turn counts a video only if it is ready before the turn ends; the daily cap counts the rest here."""
        try:
            model = self._services.model('video')
            amount = video_estimate(model, str(arguments.get('resolution') or ''), int(arguments.get('duration') or 0))
            if amount:
                self._log.record_cost('video', amount, model=model, reference=task['id'])
        except Exception:  # The video matters more than its cost record.
            logger.exception('Could not record the cost of video task %s', task['id'])
