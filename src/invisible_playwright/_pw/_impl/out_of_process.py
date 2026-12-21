# Copyright (c) Microsoft Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Port of packages/playwright-core/src/outofprocess.ts.

Python: the driver is the bundled Node.js driver, run by the PipeTransport of
transport.py. The transport reads the messages in a task and
waits for the next task after each one, as Node.js dispatches each message in its
own macrotask.
"""

import asyncio
from typing import Any, Tuple

from invisible_playwright._pw._impl._errors import listener_error_types
from invisible_playwright._pw._impl.connection import Connection
from invisible_playwright._pw._impl.playwright import Playwright
from invisible_playwright._juggler.transport import make_transport


async def start() -> Tuple[Playwright, "PlaywrightClient"]:
    client = PlaywrightClient()
    # MODIFIED by invisible_playwright: stop the client if initialization fails
    # so worker threads and reader tasks are never leaked.
    try:
        playwright = await client._playwright
    except BaseException:
        if not client._playwright.done():
            client._playwright.cancel()
        await client.stop()
        raise
    return playwright, client


class PlaywrightClient:
    def __init__(self, dispatcher_fiber: Any = None) -> None:
        # Python: the sync API passes the greenlet that runs the loop, see
        # playwright/sync_api/_context_manager.py.
        loop = asyncio.get_running_loop()
        self._close_promise: "asyncio.Future[None]" = loop.create_future()
        self._reader_started = False
        connection = Connection(loop, dispatcher_fiber=dispatcher_fiber)
        # MODIFIED by invisible_playwright: the transport is the in-process
        # server, from `make_transport` (`_juggler/transport.py`).
        self._transport = transport = make_transport(loop)
        connection._transport = transport  # type: ignore[attr-defined]
        self._connection = connection
        connection.onmessage = lambda message: transport.send(message)

        def on_message(message: Any) -> None:
            # Python: an exception in a listener crashes Node.js; here the next API
            # call raises it, and the transport goes on, also for pytest outcomes.
            try:
                connection.dispatch(message)
            except listener_error_types() as error:
                connection._on_event_listener_error(error)

        transport.on_message = on_message
        self._playwright = asyncio.ensure_future(self._run(connection))

    async def _run(self, connection: Connection) -> Playwright:
        try:
            await self._transport.connect()
        except BaseException:
            # Python: the driver did not start, so stop() has nothing to wait for.
            if not self._close_promise.done():
                self._close_promise.set_result(None)
            raise
        reader = asyncio.ensure_future(self._transport.run())
        self._reader_started = True

        def on_close(reader: "asyncio.Future[None]") -> None:
            # Python: reads the error of the reader, so that asyncio does not log it
            # as never retrieved.
            if not reader.cancelled():
                reader.exception()
            if not self._close_promise.done():
                self._close_promise.set_result(None)
            # Python: the calls in flight fail when the driver goes away; upstream
            # leaves them pending.
            connection.close()

        reader.add_done_callback(on_close)
        initialize = asyncio.ensure_future(connection.initialize_playwright())
        done, _ = await asyncio.wait(
            {initialize, self._transport.on_error_future},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if initialize not in done:
            initialize.cancel()
        return next(iter(done)).result()

    async def stop(self) -> None:
        # MODIFIED by invisible_playwright: settle _close_promise if stop() runs
        # before the reader task was created.
        if not self._close_promise.done():
            self._transport.request_stop()
            if not self._reader_started:
                self._close_promise.set_result(None)
        await self._close_promise
