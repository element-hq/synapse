#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2018-2021 The Matrix.org Foundation C.I.C.
# Copyright (C) 2023 New Vector, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
# Originally licensed under the Apache License, Version 2.0:
# <http://www.apache.org/licenses/LICENSE-2.0>.
#
# [This file includes modifications made by New Vector Limited]
#
#
import contextlib
import hashlib
import json
import logging
import os
import shutil
import tempfile
from contextlib import closing
from io import BytesIO
from types import TracebackType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    BinaryIO,
    Callable,
    Sequence,
    cast,
)
from uuid import uuid4

import attr
from zope.interface import implementer

from twisted.internet import interfaces
from twisted.internet.defer import Deferred
from twisted.internet.interfaces import IConsumer

from synapse.api.errors import NotFoundError
from synapse.logging.context import defer_to_thread, run_in_background
from synapse.logging.opentracing import start_active_span, trace, trace_with_opname
from synapse.media.storage_provider import FileStorageProviderBackend
from synapse.util.clock import Clock
from synapse.util.duration import Duration
from synapse.util.file_consumer import BackgroundFileConsumer

from ..types import JsonDict
from ._base import FileInfo, Responder, ThreadedFileSender
from .filepath import MediaFilePaths

if TYPE_CHECKING:
    from synapse.media.storage_provider import StorageProvider
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

CRLF = b"\r\n"


class SHA256TransparentIOWriter:
    """Will generate a SHA256 hash from a source stream transparently.

    Args:
        source: Source stream.
    """

    def __init__(self, source: BinaryIO):
        self._hash = hashlib.sha256()
        self._source = source

    def write(self, buffer: bytes | bytearray) -> int:
        """Wrapper for source.write()

        Args:
            buffer

        Returns:
            the value of source.write()
        """
        res = self._source.write(buffer)
        self._hash.update(buffer)
        return res

    def hexdigest(self) -> str:
        """The digest of the written or read value.

        Returns:
            The digest in hex formaat.
        """
        return self._hash.hexdigest()

    def wrap(self) -> BinaryIO:
        # This class implements a subset the IO interface and passes through everything else via __getattr__
        return cast(BinaryIO, self)

    # Passthrough any other calls
    def __getattr__(self, attr_name: str) -> Any:
        return getattr(self._source, attr_name)


class SHA256TransparentIOReader:
    """Will generate a SHA256 hash from a source stream transparently.

    Args:
        source: Source IO stream.
    """

    def __init__(self, source: IO):
        self._hash = hashlib.sha256()
        self._source = source

    def read(self, n: int = -1) -> bytes:
        """Wrapper for source.read()

        Args:
            n

        Returns:
            the value of source.read()
        """
        bytes = self._source.read(n)
        self._hash.update(bytes)
        return bytes

    def hexdigest(self) -> str:
        """The digest of the written or read value.

        Returns:
            The digest in hex formaat.
        """
        return self._hash.hexdigest()

    def wrap(self) -> IO:
        # This class implements a subset the IO interface and passes through everything else via __getattr__
        return cast(IO, self)

    # Passthrough any other calls
    def __getattr__(self, attr_name: str) -> Any:
        return getattr(self._source, attr_name)


class MediaStorage:
    """Responsible for storing/fetching files from storage providers.

    Args:
        hs
        filepaths
        storage_providers: List of StorageProvider that are used to fetch and store files.
        local_provider: Optional local file storage provider for caching media on disk.
    """

    def __init__(
        self,
        hs: "HomeServer",
        filepaths: MediaFilePaths,
        storage_providers: Sequence["StorageProvider"],
        local_provider: "FileStorageProviderBackend | None" = None,
    ):
        self.hs = hs
        self.reactor = hs.get_reactor()
        self.filepaths = filepaths
        self.storage_providers = storage_providers
        self.local_provider = local_provider
        self.local_media_directory: str | None = None
        if local_provider is not None:
            self.local_media_directory = local_provider.base_directory
        self._spam_checker_module_callbacks = hs.get_module_api_callbacks().spam_checker
        self.clock = hs.get_clock()

    @trace_with_opname("MediaStorage.store_file")
    async def store_file(self, source: IO, file_info: FileInfo) -> str:
        """Write `source` to the on disk media store, and also any other
        configured storage providers

        Args:
            source: A file like object that should be written
            file_info: Info about the file to store

        Returns:
            the file path written to in the primary media store
        """
        async with self.store_into_file(file_info) as (f, fname):
            # Write to the main media repository
            await self.write_to_file(source, f)

        return fname

    @trace_with_opname("MediaStorage.write_to_file")
    async def write_to_file(self, source: IO, output: IO) -> None:
        """Asynchronously write the `source` to `output`."""
        await defer_to_thread(self.reactor, _write_file_synchronously, source, output)

    @trace_with_opname("MediaStorage.store_into_file")
    @contextlib.asynccontextmanager
    async def store_into_file(
        self, file_info: FileInfo
    ) -> AsyncIterator[tuple[BinaryIO, str]]:
        """Async Context manager used to get a file like object to write into, as
        described by file_info.

        Actually yields a 2-tuple (file, media_filepath,), where file is a file
        like object that can be written to and media_filepath is the absolute path
        the file will be stored at on disk.

        When there is a local media store, the file is written to a temporary
        file next to `media_filepath`, and only moved to `media_filepath` once the
        caller has finished writing it and it has passed the spam checker. That
        way concurrent writers of the same file (e.g. two requests generating the
        same thumbnail) never expose a partially written file to readers.

        media_filepath can be used to read the contents from after the context
        manager exits, e.g. to generate thumbnails. It must not be read from
        before then, as it may not exist yet (or still hold an older version).

        Args:
            file_info: Info about the file to store

        Example:

            async with media_storage.store_into_file(info) as (f, media_filepath,):
                # .. write into f ...
        """

        path = self._file_info_to_path(file_info)
        is_temp_file = False
        media_filepath: str | None = None
        # The file actually written into, when it differs from `media_filepath`
        # (i.e. it is moved into place once complete).
        partial_filepath: str | None = None

        # The caller writes into the file while we are suspended at `yield`, so
        # that must happen inside the `try` to clean up the file if they raise.
        try:
            if self.local_provider:
                media_filepath = os.path.join(self.local_media_directory, path)  # type: ignore[arg-type]
                os.makedirs(os.path.dirname(media_filepath), exist_ok=True)

                # A unique name, so that concurrent writers don't write into the
                # same file. It is in the same directory as `media_filepath` so
                # that it is on the same filesystem, which makes `os.replace`
                # below atomic.
                partial_filepath = f"{media_filepath}.{uuid4().hex}.partial"

                with start_active_span("writing to main media repo"):
                    with open(partial_filepath, "wb") as f:
                        yield f, media_filepath
            else:
                # No local provider, write to temp file
                is_temp_file = True
                with tempfile.NamedTemporaryFile(delete=False) as f:
                    media_filepath = f.name
                    yield cast(BinaryIO, f), media_filepath

            # Spam check and store to other providers (runs for both local and temp file cases)
            with start_active_span("spam checking and writing to storage providers"):
                spam_check = (
                    await self._spam_checker_module_callbacks.check_media_file_for_spam(
                        ReadableFileWrapper(
                            self.clock, partial_filepath or media_filepath
                        ),
                        file_info,
                    )
                )
                if spam_check != self._spam_checker_module_callbacks.NOT_SPAM:
                    logger.info("Blocking media due to spam checker")
                    # Note that we'll delete the stored media, due to the
                    # try/except below. The media also won't be stored in
                    # the DB.
                    # We currently ignore any additional field returned by
                    # the spam-check API.
                    raise SpamMediaException(errcode=spam_check[0])

                if partial_filepath is not None:
                    # Atomically move the complete file into place. This must
                    # happen before storing to the storage providers, as they
                    # copy the file from the local media store.
                    os.replace(partial_filepath, media_filepath)
                    partial_filepath = None

                for provider in self.storage_providers:
                    with start_active_span(str(provider)):
                        await provider.store_file(path, file_info)

                # If using a temp file, delete it after uploading to storage providers
                if is_temp_file:
                    try:
                        os.remove(media_filepath)
                    except Exception:
                        pass

        except Exception as e:
            # If the file wasn't moved into place yet, only remove our own
            # partial file: `media_filepath` may hold a complete copy written by
            # someone else.
            filepath_to_remove = partial_filepath or media_filepath
            if filepath_to_remove is not None:
                try:
                    os.remove(filepath_to_remove)
                except Exception:
                    pass

            raise e from None

    async def fetch_media(self, file_info: FileInfo) -> Responder | None:
        """Attempts to fetch media described by file_info from the configured storage providers.

        Args:
            file_info: Metadata about the media file

        Returns:
            Returns a Responder if the file was found, otherwise None.
        """
        # URL cache files are stored locally and should not go through storage providers
        if file_info.url_cache:
            path = self._file_info_to_path(file_info)
            if self.local_provider:
                local_path = os.path.join(self.local_media_directory, path)  # type: ignore[arg-type]
                if os.path.isfile(local_path):
                    # Import here to avoid circular import
                    from .media_storage import FileResponder

                    return FileResponder(self.hs, open(local_path, "rb"))
            return None

        paths = [self._file_info_to_path(file_info)]

        # fallback for remote thumbnails with no method in the filename
        if file_info.thumbnail and file_info.server_name:
            paths.append(
                self.filepaths.remote_media_thumbnail_rel_legacy(
                    server_name=file_info.server_name,
                    file_id=file_info.file_id,
                    width=file_info.thumbnail.width,
                    height=file_info.thumbnail.height,
                    content_type=file_info.thumbnail.type,
                )
            )

        # Check local provider first, then other storage providers
        if self.local_provider:
            for path in paths:
                res: Any = await self.local_provider.fetch(path, file_info)
                if res:
                    logger.debug("Streaming %s from %s", path, self.local_provider)
                    return res
                logger.debug("%s not found on %s", path, self.local_provider)

        for provider in self.storage_providers:
            for path in paths:
                res = await provider.fetch(path, file_info)
                if res:
                    logger.debug("Streaming %s from %s", path, provider)
                    return res
                logger.debug("%s not found on %s", path, provider)

        return None

    @trace
    @contextlib.asynccontextmanager
    async def ensure_media_is_in_local_cache(
        self, file_info: FileInfo
    ) -> AsyncIterator[str]:
        """Async context manager that ensures the given file is in the local cache.
        Attempts to download it from storage providers if it isn't.

        When no local provider is configured, the file is downloaded to a temporary
        location and automatically cleaned up when the context manager exits.

        Args:
            file_info

        Yields:
            Full path to local file

        Example:
            async with media_storage.ensure_media_is_in_local_cache(file_info) as path:
                # use path to read the file
        """
        path = self._file_info_to_path(file_info)
        if self.local_provider:
            local_path = os.path.join(self.local_media_directory, path)  # type: ignore[arg-type]
            if os.path.exists(local_path):
                yield local_path
                return

            # Fallback for paths without method names
            # Should be removed in the future
            if file_info.thumbnail and file_info.server_name:
                legacy_path = self.filepaths.remote_media_thumbnail_rel_legacy(
                    server_name=file_info.server_name,
                    file_id=file_info.file_id,
                    width=file_info.thumbnail.width,
                    height=file_info.thumbnail.height,
                    content_type=file_info.thumbnail.type,
                )
                legacy_local_path = os.path.join(
                    self.local_media_directory,  # type: ignore[arg-type]
                    legacy_path,
                )
                if os.path.exists(legacy_local_path):
                    yield legacy_local_path
                    return

            os.makedirs(os.path.dirname(local_path), exist_ok=True)

            for provider in self.storage_providers:
                remote_res: Any = await provider.fetch(path, file_info)
                if remote_res:
                    with remote_res:
                        consumer = BackgroundFileConsumer(
                            open(local_path, "wb"), self.reactor
                        )
                        await remote_res.write_to_consumer(consumer)
                        await consumer.wait()
                    yield local_path
                    return

            raise NotFoundError()
        else:
            # No local provider, download to temp file and clean up after use
            for provider in self.storage_providers:
                res: Any = await provider.fetch(path, file_info)
                if res:
                    temp_path = None
                    try:
                        with tempfile.NamedTemporaryFile(
                            delete=False, suffix=os.path.splitext(path)[1]
                        ) as tmp:
                            temp_path = tmp.name
                        with res:
                            consumer = BackgroundFileConsumer(
                                open(temp_path, "wb"), self.reactor
                            )
                            await res.write_to_consumer(consumer)
                            await consumer.wait()
                        yield temp_path
                    finally:
                        if temp_path:
                            try:
                                os.remove(temp_path)
                            except Exception:
                                pass
                    return

            raise NotFoundError()

    @trace
    def _file_info_to_path(self, file_info: FileInfo) -> str:
        """Converts file_info into a relative path.

        The path is suitable for storing files under a directory, e.g. used to
        store files on local FS under the base media repository directory.
        """
        if file_info.url_cache:
            if file_info.thumbnail:
                return self.filepaths.url_cache_thumbnail_rel(
                    media_id=file_info.file_id,
                    width=file_info.thumbnail.width,
                    height=file_info.thumbnail.height,
                    content_type=file_info.thumbnail.type,
                    method=file_info.thumbnail.method,
                )
            return self.filepaths.url_cache_filepath_rel(file_info.file_id)

        if file_info.server_name:
            if file_info.thumbnail:
                return self.filepaths.remote_media_thumbnail_rel(
                    server_name=file_info.server_name,
                    file_id=file_info.file_id,
                    width=file_info.thumbnail.width,
                    height=file_info.thumbnail.height,
                    content_type=file_info.thumbnail.type,
                    method=file_info.thumbnail.method,
                )
            return self.filepaths.remote_media_filepath_rel(
                file_info.server_name, file_info.file_id
            )

        if file_info.thumbnail:
            return self.filepaths.local_media_thumbnail_rel(
                media_id=file_info.file_id,
                width=file_info.thumbnail.width,
                height=file_info.thumbnail.height,
                content_type=file_info.thumbnail.type,
                method=file_info.thumbnail.method,
            )
        return self.filepaths.local_media_filepath_rel(file_info.file_id)


@trace
def _write_file_synchronously(source: IO, dest: IO) -> None:
    """Write `source` to the file like `dest` synchronously. Should be called
    from a thread.

    Args:
        source: A file like object that's to be written
        dest: A file like object to be written to
    """
    source.seek(0)  # Ensure we read from the start of the file
    shutil.copyfileobj(source, dest)


class FileResponder(Responder):
    """Wraps an open file that can be sent to a request.

    Args:
        open_file: A file like object to be streamed to the client,
            is closed when finished streaming.
    """

    def __init__(self, hs: "HomeServer", open_file: BinaryIO):
        self.hs = hs
        self.open_file = open_file

    def write_to_consumer(self, consumer: IConsumer) -> Deferred:
        return ThreadedFileSender(self.hs).beginFileTransfer(self.open_file, consumer)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.open_file.close()


class SpamMediaException(NotFoundError):
    """The media was blocked by a spam checker, so we simply 404 the request (in
    the same way as if it was quarantined).
    """


class QuarantinedMediaException(NotFoundError):
    """The media matched the hash of existing quarantined media, so we 404 the
    request (in the same way as if the media itself had been quarantined).
    """


@attr.s(slots=True, auto_attribs=True)
class ReadableFileWrapper:
    """Wrapper that allows reading a file in chunks, yielding to the reactor,
    and writing to a callback.

    This is simplified `FileSender` that takes an IO object rather than an
    `IConsumer`.
    """

    CHUNK_SIZE = 2**14

    clock: Clock
    path: str

    async def write_chunks_to(self, callback: Callable[[bytes], object]) -> None:
        """Reads the file in chunks and calls the callback with each chunk."""

        with open(self.path, "rb") as file:
            while True:
                chunk = file.read(self.CHUNK_SIZE)
                if not chunk:
                    break

                callback(chunk)

                # We yield to the reactor by sleeping for 0 seconds.
                await self.clock.sleep(Duration(seconds=0))


@implementer(interfaces.IConsumer)
@implementer(interfaces.IPushProducer)
class MultipartFileConsumer:
    """Wraps a given consumer so that any data that gets written to it gets
    converted to a multipart format.
    """

    def __init__(
        self,
        clock: Clock,
        wrapped_consumer: interfaces.IConsumer,
        file_content_type: str,
        json_object: JsonDict,
        disposition: str,
        content_length: int | None,
    ) -> None:
        self.clock = clock
        self.wrapped_consumer = wrapped_consumer
        self.json_field = json_object
        self.json_field_written = False
        self.file_headers_written = False
        self.file_content_type = file_content_type
        self.boundary = uuid4().hex.encode("ascii")

        # The producer that registered with us, and if it's a push or pull
        # producer.
        self.producer: "interfaces.IProducer" | None = None
        self.streaming: bool | None = None

        # Whether the wrapped consumer has asked us to pause.
        self.paused = False

        self.length = content_length
        self.disposition = disposition

    ### IConsumer APIs ###

    def registerProducer(
        self, producer: "interfaces.IProducer", streaming: bool
    ) -> None:
        """
        Register to receive data from a producer.

        This sets self to be a consumer for a producer.  When this object runs
        out of data (as when a send(2) call on a socket succeeds in moving the
        last data from a userspace buffer into a kernelspace buffer), it will
        ask the producer to resumeProducing().

        For L{IPullProducer} providers, C{resumeProducing} will be called once
        each time data is required.

        For L{IPushProducer} providers, C{pauseProducing} will be called
        whenever the write buffer fills up and C{resumeProducing} will only be
        called when it empties.  The consumer will only call C{resumeProducing}
        to balance a previous C{pauseProducing} call; the producer is assumed
        to start in an un-paused state.

        @param streaming: C{True} if C{producer} provides L{IPushProducer},
            C{False} if C{producer} provides L{IPullProducer}.

        @raise RuntimeError: If a producer is already registered.
        """
        self.producer = producer
        self.streaming = streaming

        self.wrapped_consumer.registerProducer(self, True)

        # kick off producing if `self.producer` is not a streaming producer
        if not streaming:
            self.resumeProducing()

    def unregisterProducer(self) -> None:
        """
        Stop consuming data from a producer, without disconnecting.
        """
        self.wrapped_consumer.write(CRLF + b"--" + self.boundary + b"--" + CRLF)
        self.wrapped_consumer.unregisterProducer()
        self.paused = True

    def write(self, data: bytes) -> None:
        """
        The producer will write data by calling this method.

        The implementation must be non-blocking and perform whatever
        buffering is necessary.  If the producer has provided enough data
        for now and it is a L{IPushProducer}, the consumer may call its
        C{pauseProducing} method.
        """
        if not self.json_field_written:
            self.wrapped_consumer.write(CRLF + b"--" + self.boundary + CRLF)

            content_type = Header(b"Content-Type", b"application/json")
            self.wrapped_consumer.write(bytes(content_type) + CRLF)

            json_field = json.dumps(self.json_field)
            json_bytes = json_field.encode("utf-8")
            self.wrapped_consumer.write(CRLF + json_bytes)
            self.wrapped_consumer.write(CRLF + b"--" + self.boundary + CRLF)

            self.json_field_written = True

        # if we haven't written the content type yet, do so
        if not self.file_headers_written:
            type = self.file_content_type.encode("utf-8")
            content_type = Header(b"Content-Type", type)
            self.wrapped_consumer.write(bytes(content_type) + CRLF)
            disp_header = Header(b"Content-Disposition", self.disposition)
            self.wrapped_consumer.write(bytes(disp_header) + CRLF + CRLF)
            self.file_headers_written = True

        self.wrapped_consumer.write(data)

    ### IPushProducer APIs ###

    def stopProducing(self) -> None:
        """
        Stop producing data.

        This tells a producer that its consumer has died, so it must stop
        producing data for good.
        """
        assert self.producer is not None
        self.paused = True
        self.producer.stopProducing()

    def pauseProducing(self) -> None:
        """
        Pause producing data.

        Tells a producer that it has produced too much data to process for
        the time being, and to stop until C{resumeProducing()} is called.
        """
        assert self.producer is not None
        self.paused = True

        if self.streaming:
            cast("interfaces.IPushProducer", self.producer).pauseProducing()
        else:
            self.paused = True

    def resumeProducing(self) -> None:
        """
        Resume producing data.

        This tells a producer to re-add itself to the main loop and produce
        more data for its consumer.
        """
        assert self.producer is not None

        if self.streaming:
            cast("interfaces.IPushProducer", self.producer).resumeProducing()
        else:
            # If the producer is not a streaming producer we need to start
            # repeatedly calling  `resumeProducing` in a loop.
            run_in_background(self._resumeProducingRepeatedly)

    def content_length(self) -> int | None:
        """
        Calculate the content length of the multipart response
        in bytes.
        """
        if self.length is None:
            return None
        # calculate length of json field and content-type, disposition headers
        json_field = json.dumps(self.json_field)
        json_bytes = json_field.encode("utf-8")
        json_length = len(json_bytes)

        type = self.file_content_type.encode("utf-8")
        content_type = Header(b"Content-Type", type)
        type_length = len(bytes(content_type))

        disp = self.disposition.encode("utf-8")
        disp_header = Header(b"Content-Disposition", disp)
        disp_length = len(bytes(disp_header))

        # 156 is the length of the elements that aren't variable, ie
        # CRLFs and boundary strings, etc
        self.length += json_length + type_length + disp_length + 156

        return self.length

    ### Internal APIs. ###

    async def _resumeProducingRepeatedly(self) -> None:
        assert self.producer is not None
        assert not self.streaming
        producer = cast("interfaces.IPullProducer", self.producer)

        self.paused = False
        while not self.paused:
            producer.resumeProducing()
            await self.clock.sleep(Duration(seconds=0))


class Header:
    """
    `Header` This class is a tiny wrapper that produces
    request headers. We can't use standard python header
    class because it encodes unicode fields using =? bla bla ?=
    encoding, which is correct, but no one in HTTP world expects
    that, everyone wants utf-8 raw bytes. (stolen from treq.multipart)

    """

    def __init__(
        self,
        name: bytes,
        value: Any,
        params: list[tuple[Any, Any]] | None = None,
    ):
        self.name = name
        self.value = value
        self.params = params or []

    def add_param(self, name: Any, value: Any) -> None:
        self.params.append((name, value))

    def __bytes__(self) -> bytes:
        with closing(BytesIO()) as h:
            h.write(self.name + b": " + escape(self.value).encode("us-ascii"))
            if self.params:
                for name, val in self.params:
                    h.write(b"; ")
                    h.write(escape(name).encode("us-ascii"))
                    h.write(b"=")
                    h.write(b'"' + escape(val).encode("utf-8") + b'"')
            h.seek(0)
            return h.read()


def escape(value: str | bytes) -> str:
    """
    This function prevents header values from corrupting the request,
    a newline in the file name parameter makes form-data request unreadable
    for a majority of parsers. (stolen from treq.multipart)
    """
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    return value.replace("\r", "").replace("\n", "").replace('"', '\\"')
