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

# The implementation of every class in the generated API. The generated API
# imports them from here, so the generator does not need to know which module
# holds each class. The expect() matchers are not part of the JS client; the
# Python ones are in assertions.py.

from invisible_playwright._pw._impl.assertions import (
    APIResponseAssertions,
    LocatorAssertions,
    PageAssertions,
)
from invisible_playwright._pw._impl.browser import Browser
from invisible_playwright._pw._impl.browser_context import BrowserContext
from invisible_playwright._pw._impl.browser_type import BrowserType
from invisible_playwright._pw._impl.cdp_session import CDPSession
from invisible_playwright._pw._impl.clock import Clock
from invisible_playwright._pw._impl.console_message import ConsoleMessage
from invisible_playwright._pw._impl.credentials import Credentials
from invisible_playwright._pw._impl.debugger import Debugger
from invisible_playwright._pw._impl.dialog import Dialog
from invisible_playwright._pw._impl.disposable import Disposable
from invisible_playwright._pw._impl.download import Download
from invisible_playwright._pw._impl.element_handle import ElementHandle
from invisible_playwright._pw._impl.fetch import APIRequest, APIRequestContext, APIResponse
from invisible_playwright._pw._impl.file_chooser import FileChooser
from invisible_playwright._pw._impl.frame import Frame
from invisible_playwright._pw._impl.input import Keyboard, Mouse, Touchscreen
from invisible_playwright._pw._impl.js_handle import JSHandle
from invisible_playwright._pw._impl.locator import FrameLocator, Locator
from invisible_playwright._pw._impl.network import (
    Request,
    Response,
    Route,
    WebSocket,
    WebSocketRoute,
)
from invisible_playwright._pw._impl.page import Page
from invisible_playwright._pw._impl.playwright import Playwright
from invisible_playwright._pw._impl.screencast import Screencast
from invisible_playwright._pw._impl.selectors import Selectors
from invisible_playwright._pw._impl.tracing import Tracing
from invisible_playwright._pw._impl.video import Video
from invisible_playwright._pw._impl.web_error import WebError
from invisible_playwright._pw._impl.web_mcp import WebMCP
from invisible_playwright._pw._impl.web_storage import WebStorage
from invisible_playwright._pw._impl.worker import Worker

__all__ = [
    "APIRequest",
    "APIRequestContext",
    "APIResponse",
    "APIResponseAssertions",
    "Browser",
    "BrowserContext",
    "BrowserType",
    "CDPSession",
    "Clock",
    "ConsoleMessage",
    "Credentials",
    "Debugger",
    "Dialog",
    "Disposable",
    "Download",
    "ElementHandle",
    "FileChooser",
    "Frame",
    "FrameLocator",
    "JSHandle",
    "Keyboard",
    "Locator",
    "LocatorAssertions",
    "Mouse",
    "Page",
    "PageAssertions",
    "Playwright",
    "Request",
    "Response",
    "Route",
    "Screencast",
    "Selectors",
    "Touchscreen",
    "Tracing",
    "Video",
    "WebError",
    "WebMCP",
    "WebSocket",
    "WebSocketRoute",
    "WebStorage",
    "Worker",
]
