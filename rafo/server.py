import datetime
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse
from streaming_form_data import StreamingFormDataParser
from streaming_form_data.targets import FileTarget, ValueTarget
from streaming_form_data.validators import MaxSizeValidator, ValidationError

from rafo import VERSION
from rafo.baserow_orm import TableLinkField
from rafo.config import notification, settings
from rafo.file_worker import FileWorker
from rafo.log import logger
from rafo.mail import Mail
from rafo.mairlist import MAirListExport
from rafo.model import BaserowPerson, BaserowShow, BaserowUpload, ProducerUploadData, UploadStates
from rafo.ntfy import Ntfy
from rafo.omnia.upload_export import OmniaUploadExport


app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


@app.get("/")
async def root(request: Request):
    return templates.TemplateResponse("index.html.jinja2", {"request": request, "version": VERSION, "notification": notification})


@app.get("/help")
async def help(request: Request):
    return templates.TemplateResponse("help.html.jinja2", {"request": request, "version": VERSION, "notification": notification})


@app.get("/upload/{uuid}")
async def upload(
    request: Request,
    uuid: str,
):
    data = {
        "request": request,
        "requested_uuid": uuid,
        "base_url": settings.base_url,
        "version": VERSION,
        "notification": notification,
    }
    return templates.TemplateResponse("upload.html.jinja2", data)


@app.get("/upload/{id}/omnia_export")
async def upload_omnia_export(
    request: Request,
    id: int,
    key: str,
):
    if key != settings.webhook_secret:
        raise HTTPException(
            status_code=403,
            detail="operation forbidden"
        )
    data = {
        "request": request,
        "base_url": settings.base_url,
        "version": VERSION,
        "notification": notification,
    }
    return templates.TemplateResponse("upload_omnia_export.html.jinja2", data)


@app.get("/api/producer_for_upload/{uuid}")
async def producer_for_upload_info(
    uuid: str,
):
    try:
        data = await ProducerUploadData.from_db(uuid)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"Unter dieser URL kann kein Formular gefunden werden. Stelle bitte sicher, dass du den Link korrekt kopiert hast und probiere es nochmals.")
    except Exception as e:
        # TODO: Log this
        raise HTTPException(
            status_code=500,
            detail=f"Exception, {e}",
        )
    return data


@app.get("/api/upload/{id}/omnia_export")
async def api_upload_omnia_export(
    request: Request,
    id: int,
    key: str,
):
    if key != settings.webhook_secret:
        raise HTTPException(
            status_code=403,
            detail="operation forbidden"
        )
    export = OmniaUploadExport(id)
    return StreamingResponse(
        export.run(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

@app.get("/api/upload/{id}/mairlist_export")
async def api_upload_mairlist_export(
    request: Request,
    id: int,
    key: str,
):
    if key != settings.webhook_secret:
        raise HTTPException(
            status_code=403,
            detail="operation forbidden"
        )
    export = MAirListExport(id)
    return StreamingResponse(
        export.run(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

class MaxBodySizeException(Exception):
    def __init__(self, body_len: int):
        self.body_len = body_len


class MaxBodySizeValidator:
    def __init__(self, max_size: int):
        self.body_len = 0
        self.max_size = max_size

    def __call__(self, chunk: bytes):
        self.body_len += len(chunk)
        if self.body_len > self.max_size:
            raise MaxBodySizeException(self.body_len)


async def _notify_safely(notify, upload: BaserowUpload):
    """
    Runs a notification (mail, ntfy) so that a failure is only logged. It must
    neither affect the upload nor stop the other notifications.
    """
    try:
        await notify(upload)
    except Exception:
        logger.exception(
            f"Notification {getattr(notify, '__qualname__', notify)} failed for upload {upload.row_id}")


@app.post("/api/upload/{uuid}")
async def upload_file(
    request: Request,
    uuid: str,
    background_tasks: BackgroundTasks,
):
    # TODO: Change this to tmp folder
    temp_folder = Path(tempfile.mkdtemp())
    logger.debug(f"Temp folder {temp_folder} created")
    try:
        return await _receive_upload(request, temp_folder, background_tasks)
    except HTTPException as e:
        if e.status_code < 500:
            # Rejected input, the client still has the original file.
            _remove_temp_folder(temp_folder)
        else:
            logger.error(
                f"Upload failed early ({e.status_code}), temp folder {temp_folder} is kept")
        raise
    except Exception:
        # Server side failure before the raw file was uploaded, the temp folder
        # may hold the only copy of the upload. Keep it and log where it is.
        logger.exception(
            f"Upload failed early, temp folder {temp_folder} is kept")
        raise


def _remove_temp_folder(temp_folder: Path):
    try:
        shutil.rmtree(temp_folder)
    except Exception as e:
        logger.warning(f"Could not remove temp folder {temp_folder}: {e!r}")


async def _receive_upload(
    request: Request,
    temp_folder: Path,
    background_tasks: BackgroundTasks,
):
    """
    Receives the upload and hands it to the background tasks. If this raises,
    `upload_file` decides what happens with the temp folder. Once `run_all` is
    registered, the folder belongs to the `FileWorker`.
    """
    max_file_size = 1024 * 1024 * 1024 * settings.max_file_size
    body_validator = MaxBodySizeValidator(max_file_size)
    uuid = str(uuid4())
    file_path = Path(temp_folder, uuid)
    file_target = FileTarget(
        str(file_path), validator=MaxSizeValidator(max_file_size))
    cover_path = Path(temp_folder, str(uuid4()))
    cover_target = FileTarget(
        str(cover_path), validator=MaxSizeValidator(max_file_size))
    show_target = ValueTarget()
    producer_target = ValueTarget()
    title_target = ValueTarget()
    description_target = ValueTarget()
    planned_broadcast_target = ValueTarget()
    comment_target = ValueTarget()
    legacy_url_used_target = ValueTarget()
    try:
        parser = StreamingFormDataParser(headers=request.headers)
        parser.register("file", file_target)
        parser.register("cover", cover_target)
        parser.register("show", show_target)
        parser.register("producer", producer_target)
        parser.register("title", title_target)
        parser.register("description", description_target)
        parser.register("datetime", planned_broadcast_target)
        parser.register("comment", comment_target)
        parser.register("legacy_url_used", legacy_url_used_target)
        async for chunk in request.stream():
            body_validator(chunk)
            parser.data_received(chunk)
    except ClientDisconnect:
        print("Client disconnected")  # TODO: Appropriate handling and logging.
    except MaxBodySizeException as e:
        raise HTTPException(
            status_code=413, detail=f"File to big, allowed {max_file_size} bytes, received {e.body_len}")
    except ValidationError:
        raise HTTPException(
            status_code=413, detail=f"Max file size ({max_file_size} bytes) exceeded")
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"error while file upload, {e}")
    if not file_target.multipart_filename:
        raise HTTPException(
            status_code=422, detail="File/multipart name for audio file missing")
    file_path_with_extension = file_path.with_suffix(
        Path(file_target.multipart_filename).suffix)
    file_path.rename(file_path_with_extension)
    file_path = file_path_with_extension

    # Browsers send an empty file part (empty filename, no content) for an
    # unselected file input, so a missing cover must be detected by content.
    if cover_target.multipart_filename and cover_path.exists() and cover_path.stat().st_size > 0:
        cover_path_with_extension = cover_path.with_suffix(
            Path(cover_target.multipart_filename).suffix)
        cover_path.rename(cover_path_with_extension)
        cover_path = cover_path_with_extension
    else:
        cover_path = None
    try:
        planned_broadcast_at = datetime.datetime.fromisoformat(
            planned_broadcast_target.value.decode(),
        )
        # Interpret the given datetime in the configured timezone.
        planned_broadcast_at = planned_broadcast_at.replace(
            tzinfo=ZoneInfo(settings.time_zone),
        )
    except Exception as e:
        raise HTTPException(
            status_code=422, detail=f"'{planned_broadcast_target.value.decode()}' couldn't be parsed as datetime, {e}")
    comment = comment_target.value.decode()
    if comment == "":
        comment = None
    legacy_url_used = legacy_url_used_target.value.decode() == "true"

    uploader_rsl = await BaserowPerson.by_uuid(producer_target.value.decode())
    uploader = uploader_rsl.one()
    show_rsl = await BaserowShow.by_id(int(show_target.value.decode()))
    show = show_rsl.one()
    new_upload = BaserowUpload(
        row_id=-1,
        name=title_target.value.decode(),
        uploader=TableLinkField([uploader.row_link()]),
        show=TableLinkField([show.row_link()]),
        description=description_target.value.decode(),
        planned_broadcast_at=planned_broadcast_at,
        comment_producer=comment,
        state=UploadStates.initial_states(
            legacy_url_used,
            show.medium.value,
        ).to_multiple_select_field(),
    )
    upload = new_upload.create()
    worker = FileWorker(file_path, cover_path, temp_folder, upload)
    mail = Mail.from_settings()
    ntfy = Ntfy()
    background_tasks.add_task(worker.run_all)
    background_tasks.add_task(_notify_safely, mail.send_on_upload_internal, upload)
    background_tasks.add_task(_notify_safely, mail.send_on_upload_external, upload)
    background_tasks.add_task(_notify_safely, mail.send_on_upload_supervisor, upload)
    background_tasks.add_task(_notify_safely, ntfy.send_on_upload_internal, upload)
    return {
        "success": True,
    }
