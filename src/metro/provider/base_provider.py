"""The generalized provider: what every streamed chat endpoint has in common, the wire's own parts left to a
specialization — `anthropic_provider.py`, `openai_provider.py`.

Here: the request loop over SSE frames (`_frames`), the failures as metro's (`ProviderError`: a refusal
classified by its status, a dropped transport retryable, a stream that ends before its end mark), `stream` (the
frames as metro's events, the message assembled from them), `complete` (one answer; streamed when the caller
wants its text on the way), the models list's paging, `--debug`'s wire log and `close`. A wire supplies the
hooks, each called by name from here: the paths, `api_version` (a header, or None), `_params` (the request
body), `_assembler` (the stream's state, frame by frame), `_one_shot` (an unstreamed answer), `_models_params`
and `_models_page`. The `Provider` contract (`base.py`) stays a Protocol: the tests' fakes stand in for a
provider without inheriting anything.

Until 2026-12-18 all of this was `AnthropicProvider`'s own, and the wire with it (the user: "provider should be
a generalized class - with anthropic/openai specializations").
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from abc import abstractmethod
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, ClassVar, Protocol

import httpx2

from metro.provider import debug, transport
from metro.provider.base import Provider, ProviderError, RetryableProviderError
from metro.types import Message, MessageDone, ModelInfo, ProviderEvent, TextDelta, ToolSpec

LIST_MODELS_TIMEOUT = 10.0


def describe(e: BaseException) -> str:
    return f"{type(e).__name__}: {getattr(e, 'message', None) or str(e) or 'the endpoint went silent'}"


class Assembler(Protocol):
    """A wire's stream state, as the generalized loop reads it: its events per frame, its finished message, and
    whether the wire said the stream is over (`stopped`) — one that ends without it is a failure, never a
    finished message."""

    stopped: bool

    def feed(self, frame: dict[str, Any]) -> list[ProviderEvent]: ...

    def message(self) -> Message: ...


class BaseProvider(Provider):
    """Everything a streamed chat endpoint has in common (the module's docstring); a wire is a subclass with its
    five hooks. `key` empty sends no credential — a server on localhost asks none (`transport.auth_headers`)."""

    DEFAULT_BASE: ClassVar[str] = ""
    messages_path: ClassVar[str] = ""
    models_path: ClassVar[str] = ""
    end_data: ClassVar[str | None] = None  # the wire's end-of-stream line (`[DONE]`); None when the end is a frame
    end_mark: ClassVar[str] = "end"  # the stream's end, named in the failure when a stream closes without it

    def __init__(
        self,
        *,
        base_url: str | None = None,
        key: str = "",
        auth: str = "bearer",
        api_version: str | None = None,
        http_client: Any = None,
        timeout: Any = None,
        wire_log: debug.WireLog | None = None,
    ) -> None:
        self.base_url = (base_url or self.DEFAULT_BASE).rstrip("/")
        self.key = key
        self.auth = auth
        self.api_version = api_version  # a header when the wire has one (Anthropic's `anthropic-version`), else None
        self.effort = ""  # a wire's knob, read per request by `_params` where it has one; the REPL changes it live
        self.utility_effort = "low"  # complete(): the classifier and compaction summaries
        self.json_schema: dict[str, Any] | None = None  # a schema the server is asked to force (`response_format`: the
        # openai wire's, `OpenAIProvider._params`) — set on a local shadow classifier's own provider (`app.attach_shadow`);
        # a provider the loop talks through never carries one
        self.temperature: float | None = None  # the sampling temperature, sent when set (the openai wire's): None is the
        # server's own. A shadow classifier's is 0 — a verdict that flips between runs measures nothing (2026-12-21)
        self.timeout = timeout or httpx2.Timeout(600.0, connect=10.0, read=180.0, write=30.0)
        self._client: httpx2.AsyncClient = http_client or httpx2.AsyncClient(timeout=self.timeout)
        self._own_client = http_client is None
        self.wire_log = wire_log  # `--debug`: one line per request (`debug.py`); None writes nothing

    async def close(self) -> None:
        if self._own_client:
            await self._client.aclose()

    @property
    def client(self) -> httpx2.AsyncClient:
        return self._client

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        accept: str = "application/json",
    ) -> httpx2.Request:
        return transport.build_request(
            method,
            self._url(path),
            key=self.key,
            auth=self.auth,
            api_version=self.api_version,
            json_body=json_body,
            params=params,
            accept=accept,
        )

    # -- the wire's own parts ----------------------------------------------------------------------

    @abstractmethod
    def _params(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
        max_tokens: int,
        effort: str | None = None,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def _assembler(self) -> Assembler: ...

    @abstractmethod
    def _one_shot(self, doc: dict[str, Any]) -> Message:
        """An unstreamed answer's document as metro's `Message`."""

    def _models_params(self, after: str | None) -> dict[str, Any]:
        return {}  # a wire without paging sends none

    def _stream_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """A streamed request's body: the wire's `stream` flag and whatever comes with it (a wire asks for its
        usage in the last chunk, another sends nothing more)."""
        return {**params, "stream": True}

    @abstractmethod
    def _models_page(self, doc: Any) -> tuple[list[ModelInfo], str | None]:
        """A page of the models list: its rows, and the cursor of the next page — None on the last."""

    # -- the loop ----------------------------------------------------------------------------------

    async def _frames(self, params: dict[str, Any]) -> AsyncIterator[dict[str, Any] | None]:
        """The stream's frames, one by one, each parsed; None for the wire's end-of-stream line (`end_data`). An
        error object in the stream is raised at once — some endpoints answer 200 and say the error in a frame; a
        frame metro cannot read is skipped: the stream's end is the check, not one frame. The response is closed
        when the loop ends."""
        req = self._request("POST", self.messages_path, json_body=params, accept="text/event-stream")
        resp = await transport.send(self._client, req)
        source = httpx2.EventSource(resp)
        try:
            async for sse in source:
                data = sse.data.strip()
                if sse.event == "error":
                    raise transport.ApiError(200, json.loads(data) if data.startswith("{") else {"error": {"message": sse.data}})
                if not data.startswith("{"):
                    if data == self.end_data:
                        yield None
                    continue  # a ping, a comment, a keep-alive
                try:
                    frame = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if "error" in frame or frame.get("type") == "error":
                    raise transport.ApiError(200, frame)
                yield frame
        finally:
            await resp.aclose()

    async def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[ProviderEvent]:
        params = self._stream_params(self._params(model=model, system=system, messages=messages, tools=tools, max_tokens=max_tokens))
        asm = self._assembler()
        rec = debug.follow(self.wire_log, "stream", params)  # `--debug`: one line when the stream ends, is cut or fails
        failure: BaseException | None = None
        try:
            async with contextlib.aclosing(self._frames(params)) as frames:
                # closed here when the loop leaves early (a degenerate loop, a burst cut), not when the collector
                # comes for the generator: the response's connection is what keeps the endpoint generating
                async for frame in frames:
                    if frame is None:  # the wire's end-of-stream line
                        asm.stopped = True
                        continue
                    for ev in asm.feed(frame):
                        yield ev
            if not asm.stopped:
                raise RetryableProviderError(f"stream closed without a {self.end_mark}")
            message = asm.message()
            if rec is not None:
                rec.close(message)
            yield MessageDone(message)
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)  # as the caller sees it
            raise err from e
        except httpx2.HTTPError as e:  # a transport that dropped, a read that timed out, SSEError: all retryable
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        finally:
            if rec is not None:
                rec.close(error=failure)  # already closed on success: an error, or `cut` where the caller left

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        max_tokens: int,
        tools: list[ToolSpec] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Message:
        """One answer, no tools, at `utility_effort`. With `on_text` the same request is streamed and every
        text delta reported on the way (a compaction's `% complete`); the answer is the same message."""
        params = self._params(
            model=model, system=system, messages=messages, tools=tools or [], max_tokens=max_tokens, effort=self.utility_effort
        )
        rec = debug.follow(self.wire_log, "complete", params)
        failure: BaseException | None = None
        try:
            if on_text is None:
                req = self._request("POST", self.messages_path, json_body=params)
                resp = await transport.send(self._client, req)
                try:
                    message = self._one_shot(json.loads(await resp.aread()))
                finally:
                    await resp.aclose()
            else:
                asm = self._assembler()
                async with contextlib.aclosing(self._frames(self._stream_params(params))) as frames:
                    async for frame in frames:
                        if frame is None:
                            asm.stopped = True
                            continue
                        for ev in asm.feed(frame):
                            if isinstance(ev, TextDelta):
                                on_text(ev.text)
                if not asm.stopped:
                    raise RetryableProviderError(f"stream closed without a {self.end_mark}")
                message = asm.message()
            if rec is not None:
                rec.close(message)
            return message
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)
            raise err from e
        except httpx2.HTTPError as e:
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        except ValueError as e:
            failure = err = RetryableProviderError(f"unreadable answer: {e}")
            raise err from e
        finally:
            if rec is not None:
                rec.close(error=failure)

    async def list_models(self) -> list[ModelInfo]:
        """The endpoint's models: `GET {models_path}`, a page after another while `_models_page` names the next
        (a page bounded by `LIST_MODELS_TIMEOUT`). Newest first."""
        found: dict[str, ModelInfo] = {}
        after: str | None = None
        rec = debug.follow(self.wire_log, "models", {})
        failure: BaseException | None = None
        try:
            while True:
                req = self._request("GET", self.models_path, params=self._models_params(after))
                resp = await asyncio.wait_for(transport.send(self._client, req), LIST_MODELS_TIMEOUT)
                try:
                    doc = json.loads(await resp.aread())
                finally:
                    await resp.aclose()
                rows, nxt = self._models_page(doc)
                for m in rows:
                    found[m.id] = m
                if not nxt or nxt == after:  # the last page, or a cursor that does not move
                    break
                after = nxt
        except TimeoutError:
            failure = err = ProviderError(f"model list: no answer in {LIST_MODELS_TIMEOUT:.0f}s")
            raise err from None
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)
            raise err from e
        except httpx2.HTTPError as e:
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        finally:
            if rec is not None:
                rec.close(models=len(found), error=failure)
        return sorted(found.values(), key=lambda m: (m.created_at, m.id), reverse=True)


__all__ = ["Assembler", "BaseProvider", "describe"]
