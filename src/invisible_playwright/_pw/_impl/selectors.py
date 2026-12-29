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

"""Port of packages/playwright-core/src/client/selectors.ts.

Python: Selectors is not a ChannelOwner, so it keeps the event loop for the generated
API. The script of register() is a string or a file path, never a function, and the
options object is separate parameters. A set does not keep the insertion order of a
JS Set; nothing depends on that order.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Set, Union

from invisible_playwright._pw._impl.client_helper import evaluation_script
from invisible_playwright._pw._impl.errors import Error
from invisible_playwright._pw._impl.locator import set_test_id_attribute
from invisible_playwright._pw._impl.timeout_settings import NO_TIMEOUT
from invisible_playwright._pw._impl.utils.tasks import fire_and_forget

if TYPE_CHECKING:  # pragma: no cover
    from invisible_playwright._pw._impl import protocol_types as channels
    from invisible_playwright._pw._impl.browser_context import BrowserContext
    from invisible_playwright._pw._impl.playwright import Playwright


class Selectors:
    def __init__(self, playwright: "Playwright") -> None:
        self._selector_engines: List["channels.SelectorEngine"] = []
        self._test_id_attribute_name: Optional[str] = None
        self._contexts_for_selectors: Set["BrowserContext"] = set()
        # Python: the generated API reads the event loop and the dispatcher fiber of
        # each object. Playwright creates the selectors.
        self._loop = playwright._loop
        self._dispatcher_fiber = playwright._dispatcher_fiber

    async def register(
        self,
        name: str,
        script: Optional[str],
        path: Optional[Union[str, Path]],
        content_script: Optional[bool],
    ) -> None:
        # MODIFIED by invisible_playwright: custom selector engines are fixed at
        # injected-script build time and are refused immediately, even when zero
        # contexts exist.
        raise Error(
            f'selectors.register() is not supported by invisible-playwright '
            f'(cannot register selector engine "{name}"): custom selector engines '
            f'are fixed when the injected script is built'
        )

    def set_test_id_attribute(self, attribute_name: str) -> None:
        self._test_id_attribute_name = attribute_name
        set_test_id_attribute(attribute_name)
        for context in self._contexts_for_selectors:
            context._options["testIdAttributeName"] = attribute_name
            fire_and_forget(
                context._channel.setTestIdAttributeName(
                    testIdAttributeName=attribute_name, timeout=NO_TIMEOUT
                )
            )

    def _with_selector_options(self, options: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            **options,
            "selectorEngines": self._selector_engines,
            "testIdAttributeName": self._test_id_attribute_name,
        }
