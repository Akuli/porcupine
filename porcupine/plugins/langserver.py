"""Run a langserver in the background for autocompletions, jump to definition, and other language-dependent features."""

from __future__ import annotations

import collections
import dataclasses
import enum
import itertools
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from tkinter import messagebox, ttk
from typing import IO, Any, Optional, cast
from urllib.request import url2pathname

if sys.platform != "win32":
    import fcntl

from porcupine import __version__ as porcupine_version
from porcupine import get_tab_manager, menubar, tabs, textutils, utils
from porcupine.plugins import autocomplete, hover, jump_to_definition, python_venv, underlines

global_log = logging.getLogger(__name__)

# Before autocomplete: use this plugin's autocompleter, so must bind first
# After underlines: when hovering something underlined, don't ask langserver what to show
# After python_venv: needed for python_venv.get_venv() to work
setup_before = ["autocomplete"]
setup_after = ["python_venv", "underlines"]


# 1024 bytes was way too small, and with this chunk size, it
# still sometimes takes two reads to get everything (that's fine)
CHUNK_SIZE = 64 * 1024


if sys.platform == "win32":

    def _stream_to_queue(stream: IO[bytes], queue: queue.Queue[bytes]) -> None:
        while True:
            # for whatever reason, nothing works unless i go ONE BYTE at a
            # time.... this is a piece of shit
            #
            # TODO: read1() method?
            # TODO: os.read()?
            # TODO: windows api ReadFile()?
            one_fucking_byte = stream.read(1)
            if not one_fucking_byte:
                break
            queue.put(one_fucking_byte)


class NonBlockingIO:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self._process = process

        # Reads can obviously block, but flushing can block too, see #635
        # Nonblock flags don't help with writing, it raises error if it would block
        self.stdin_queue: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._write_queue_to_stdin, daemon=True).start()

        if sys.platform == "win32":
            self._stdout_read_queue: queue.Queue[bytes] = queue.Queue()
            self._stderr_read_queue: queue.Queue[bytes] = queue.Queue()
            threading.Thread(
                target=_stream_to_queue, args=[process.stdout, self._stdout_read_queue], daemon=True
            ).start()
            threading.Thread(
                target=_stream_to_queue, args=[process.stderr, self._stderr_read_queue], daemon=True
            ).start()
        else:
            # this works because we don't use .readline()
            # https://stackoverflow.com/a/1810703
            for stream in [process.stdout, process.stderr]:
                assert stream is not None
                fileno = stream.fileno()
                old_flags = fcntl.fcntl(fileno, fcntl.F_GETFL)
                new_flags = old_flags | os.O_NONBLOCK
                fcntl.fcntl(fileno, fcntl.F_SETFL, new_flags)

    def _write_queue_to_stdin(self) -> None:
        while self._process.poll() is None:
            # Why timeout: if process dies and no more to write, stop soon
            try:
                chunk = self.stdin_queue.get(timeout=5)
            except queue.Empty:  # timed out
                continue

            # Process can exit while waiting, but clean shutdown involves
            # writing messages before the process exits, so here it should
            # be still alive
            assert self._process.stdin is not None
            try:
                self._process.stdin.write(chunk)
                self._process.stdin.flush()
            except OSError:
                # There's probably another, better error message elsewhere.
                # For example, process may have died before reading all input
                break

    def read_stdout(self) -> bytes:
        if sys.platform == "win32":
            buf = bytearray()
            while True:
                try:
                    buf += self._stdout_read_queue.get(block=False)
                except queue.Empty:
                    break
            return bytes(buf)
        else:
            assert self._process.stdout is not None
            return self._process.stdout.read(CHUNK_SIZE) or b""

    def read_stderr(self) -> bytes:
        if sys.platform == "win32":
            buf = bytearray()
            while True:
                try:
                    buf += self._stderr_read_queue.get(block=False)
                except queue.Empty:
                    break
            return bytes(buf)
        else:
            assert self._process.stderr is not None
            return self._process.stderr.read(CHUNK_SIZE) or b""


def _position_tk2lsp(tk_position: str | list[int]) -> dict[str, int]:
    # this can't use tab.textwidget.index, because it needs to handle text
    # locations that don't exist anymore when text has been deleted
    if isinstance(tk_position, str):
        line, column = map(int, tk_position.split("."))
    else:
        line, column = tk_position

    # lsp line numbering starts at 0
    # tk line numbering starts at 1
    # both column numberings start at 0
    return {"line": line - 1, "character": column}


def _position_lsp2tk(lsp_position: dict[str, int]) -> str:
    return f"{lsp_position['line'] + 1}.{lsp_position['character']}"


# There doesn't seem to be standard library trick that works in all cases
# https://stackoverflow.com/q/5977576
def _file_url_to_path(file_url: str) -> Path:
    assert file_url.startswith("file://")

    if sys.platform == "win32":
        if file_url.startswith("file:///"):
            # File on this computer: 'file:///C:/Users/Akuli/Foo%20Bar.txt'
            return Path(url2pathname(file_url[8:]))
        else:
            # Network share: 'file://Server2/Share/Test/Foo%20Bar.txt'
            return Path(url2pathname(file_url[5:]))
    else:
        # 'file:///home/akuli/foo%20bar.txt'
        return Path(url2pathname(file_url[7:]))


# TODO: get jump-to-definition working again
# def _get_jump_paths_and_ranges(
#    locations: list[lsp.Location | lsp.LocationLink] | lsp.Location | None,
# ) -> Iterator[tuple[Path, lsp.Range]]:
#    if locations is None:
#        locations = []
#    if not isinstance(locations, list):
#        locations = [locations]
#
#    for location in locations:
#        assert not isinstance(location, lsp.LocationLink)  # TODO
#        yield (_file_url_to_path(location.uri), location.range)


# TODO: get hovers to work again
# def _get_hover_string(
#    hover_contents: list[lsp.MarkedString | str] | lsp.MarkedString | lsp.MarkupContent | str,
# ) -> str:
#    if isinstance(hover_contents, (lsp.MarkedString, lsp.MarkupContent)):
#        return hover_contents.value
#    if isinstance(hover_contents, list):
#        return "\n\n".join(_get_hover_string(item) for item in hover_contents)
#    return hover_contents


def _substitute_python_venv_recursively(obj: object, venv: Path | None) -> Any:
    if isinstance(obj, list):
        return [_substitute_python_venv_recursively(item, venv) for item in obj]
    if isinstance(obj, dict):
        return {key: _substitute_python_venv_recursively(value, venv) for key, value in obj.items()}
    if isinstance(obj, str):
        # This doesn't account for weird formatting tricks, but those aren't useful here anyway
        if "{python_venv}" in obj and venv is None:
            return None
        return obj.format(python_venv=str(venv))
    return obj


@dataclasses.dataclass
class LangServerConfig:
    command: str
    language_id: str
    settings: Any = dataclasses.field(default_factory=dict)


class DiagnosticSeverity(enum.IntEnum):
    Error = 1
    Warning = 2
    Information = 3
    Hint = 4


class LangServer:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        log: logging.LoggerAdapter[logging.Logger],
        project_root: Path,
    ) -> None:
        self.process = process
        self.log = log
        self._project_root = project_root

        self._io = NonBlockingIO(process)
        self._stdout_buffer = b""
        self._stderr_buffer = b""
        self.stderr_lines: collections.deque[str] = collections.deque(maxlen=100)

        # self._lsp_client = lsp.Client(trace="verbose", root_uri=)

        # TODO: get autocomplete to work again
        # self._autocompletion_requests: dict[lsp.Id, tuple[tabs.FileTab, autocomplete.Request]] = {}
        # TODO: get jump to definition to work again
        # self._jump2def_requests: dict[lsp.Id, tabs.FileTab] = {}
        # TODO: get hovers working again
        # self._hover_requests: dict[lsp.Id, tuple[tabs.FileTab, str]] = {}

        # Used for IDs and versions
        self._counter = itertools.count()

        # Values are paths of the files as the langserver knows them. Need to
        # keep track of them to handle renames properly.
        self.tabs_opened: dict[tabs.FileTab, Path] = {}

        self._initialized = False
        self._initialize_request_id = next(self._counter)
        self._shutdown_request_id: int | None = None

        self.write(
            {
                "jsonrpc": "2.0",
                "id": self._initialize_request_id,
                "method": "initialize",
                "params": {
                    "processId": os.getpid(),
                    "clientInfo": {"name": "Porcupine", "version": porcupine_version},
                    # TODO: this is somewhat deprecated, workspaceFolders might be better
                    "rootUri": project_root.as_uri(),
                    # TODO: User provided initialization options. initializationOptions?: LSPAny;
                    "capabilities": {
                        # Empty for now, because we don't support any of these optional things yet.
                    },
                },
            }
        )

    def write(self, body_json: dict[str, Any]) -> None:
        body = json.dumps(body_json)
        self.log.debug(f"writing to stdin: {body}")
        body_bytes = body.encode("utf-8")
        self._io.stdin_queue.put(
            f"Content-Length: {len(body_bytes)}\r\n\r\n".encode("ascii") + body_bytes
        )

    def is_active(self) -> bool:
        return (
            self._initialized and self._shutdown_request_id is None and self.process.poll() is None
        )

    def get_status_string(self) -> str:
        exit_code = self.process.poll()
        if exit_code is None:
            return "Running" if self._initialized else "Initializing"
        if exit_code < 0:
            return f"Killed by signal {-exit_code}"
        return f"Exited with {exit_code}"

    # returns whether this should be ran again
    def receive_data_and_handle_it(self) -> None:
        self._stdout_buffer += self._io.read_stdout()
        while b"\r\n\r\n" in self._stdout_buffer:
            headers, the_rest = self._stdout_buffer.split(b"\r\n\r\n", maxsplit=1)
            [content_length] = map(
                int,
                re.findall(r"Content-Length: (\d+)", headers.decode("ascii"), flags=re.IGNORECASE),
            )
            if len(the_rest) < content_length:
                # We haven't received enough yet.
                break
            body = the_rest[:content_length]
            self._stdout_buffer = the_rest[content_length:]

            try:
                self._handle_lsp_event(json.loads(body.decode("utf-8")))
            except Exception as e:
                self.log.exception("error while handling langserver event")

        self._stderr_buffer += self._io.read_stderr()
        *whole_lines, self._stderr_buffer = self._stderr_buffer.split(b"\n")
        for line in whole_lines:
            self.stderr_lines.append(line.rstrip(b"\r").decode("utf-8", errors="replace"))

    def _send_tab_opened_message(self, tab: tabs.FileTab) -> None:
        config = tab.settings.get("langserver", Optional[LangServerConfig])
        assert tab.path is not None

        self.write(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": tab.path.as_uri(),
                        "languageId": config.language_id,
                        "version": next(self._counter),
                        "text": tab.textwidget.get("1.0", "end - 1 char"),
                    }
                },
            }
        )

    def _handle_lsp_event(self, lsp_event: dict[str, Any]) -> None:
        self.log.debug(f"handling event: {lsp_event}")

        assert lsp_event["jsonrpc"] == "2.0"

        match lsp_event:
            case {"id": self._initialize_request_id, "result": result}:
                # TODO: do something with server capabilities
                self.log.info(f"result of initialize request: {result}")
                self.write({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                self._initialized = True
                for tab in self.tabs_opened:
                    self._send_tab_opened_message(tab)
                return

                ## TODO: this is a terrible hack:
                #   - This causes an error because sansio-lsp-client doesn't
                #     officially support workspace/didChangeConfiguration yet.
                #   - This doesn't refresh as venv changes.
                # self._lsp_client._send_request(
                #    "workspace/didChangeConfiguration",
                #    {
                #        "settings": _substitute_python_venv_recursively(
                #            self._config.settings, python_venv.get_venv(self._project_root)
                #        )
                #    },
                # )

            case {"id": self._shutdown_request_id}:
                self.write({"jsonrpc": "2.0", "method": "exit"})
                return

        # TODO: get nice quitting to work again
        #        if isinstance(lsp_event, lsp.Shutdown):
        #            self.log.debug("langserver sent Shutdown event")
        #            self._lsp_client.exit()
        #            self._get_removed_from_langservers()
        #            return

        # TODO
        #        if isinstance(lsp_event, lsp.LogMessage):
        #            # most langservers seem to use stdio instead of this
        #            loglevel_dict = {
        #                lsp.MessageType.LOG: logging.DEBUG,
        #                lsp.MessageType.INFO: logging.INFO,
        #                lsp.MessageType.WARNING: logging.WARNING,
        #                lsp.MessageType.ERROR: logging.ERROR,
        #            }
        #            self.log.log(
        #                loglevel_dict[lsp_event.type], f"message from langserver: {lsp_event.message}"
        #            )
        #            return

        # rest of these need the langserver to be active
        if not self.is_active():
            self.log.warning(f"ignoring event because langserver is not active: {lsp_event}")
            return

        match lsp_event:
            case {"method": "textDocument/publishDiagnostics", "params": params}:
                matching_tabs = [
                    tab
                    for tab, path in self.tabs_opened.items()
                    if path.as_uri() == params["uri"]
                ]
                if not matching_tabs:
                    # Some langservers send diagnostics to closed tabs
                    self.log.debug(
                        f"textDocument/publishDiagnostics sent to closed tab: {lsp_event}"
                    )
                    return
                [tab] = matching_tabs

                tab.event_generate(
                    "<<SetUnderlines>>",
                    data=underlines.Underlines(
                        id="diagnostics",
                        underline_list=[
                            underlines.Underline(
                                start=_position_lsp2tk(diagnostic["range"]["start"]),
                                end=_position_lsp2tk(diagnostic["range"]["end"]),
                                # TODO: fancier tooltips? there's at least code, codeDescription, source
                                tooltip_text=(
                                    (diagnostic["source"] + ": " if "source" in diagnostic else "")
                                    + diagnostic["message"]
                                ),
                                color=(
                                    "red"
                                    # TODO: there are plenty of other severities than ERROR and WARNING
                                    if diagnostic.get("severity", DiagnosticSeverity.Error)
                                    == DiagnosticSeverity.Error
                                    else "orange"
                                ),
                            )
                            for diagnostic in sorted(
                                params["diagnostics"],
                                # error red underlines should be shown over orange warning underlines
                                key=(lambda diagn: diagn.get("severity", DiagnosticSeverity.Error)),
                                reverse=True,
                            )
                        ],
                    ),
                )

            case _:
                raise NotImplementedError(json.dumps(lsp_event, indent=2))

    #        if isinstance(lsp_event, lsp.Initialized):
    #            self.log.info(
    #                "langserver initialized, capabilities:\n" + pprint.pformat(lsp_event.capabilities)
    #            )
    #
    #            for tab in self.tabs_opened:
    #                self._send_tab_opened_message(tab)
    #
    #            return
    #
    #        if isinstance(lsp_event, lsp.Completion):
    #            tab, req = self._autocompletion_requests.pop(lsp_event.message_id)
    #            if tab not in self.tabs_opened:
    #                # I wouldn't be surprised if some langserver sent completions to closed tabs
    #                self.log.debug(f"Completion sent to closed tab: {lsp_event}")
    #                return
    #
    #            # this is "open to interpretation", as the lsp spec says
    #            # TODO: use textEdit when available (need to find langserver that
    #            #       gives completions with textEdit for that to work)
    #            before_cursor = tab.textwidget.get(f"{req.cursor_pos} linestart", req.cursor_pos)
    #            match = re.fullmatch(r".*?(\w*)", before_cursor)
    #            assert match is not None
    #            prefix_len = len(match.group(1))
    #
    #            assert lsp_event.completion_list is not None
    #            tab.event_generate(
    #                "<<AutoCompletionResponse>>",
    #                data=autocomplete.Response(
    #                    id=req.id,
    #                    completions=[
    #                        autocomplete.Completion(
    #                            display_text=item.label,
    #                            replace_start=tab.textwidget.index(
    #                                f"{req.cursor_pos} - {prefix_len} chars"
    #                            ),
    #                            replace_end=req.cursor_pos,
    #                            replace_text=item.insertText or item.label,
    #                            # TODO: is slicing necessary here?
    #                            filter_text=(item.filterText or item.insertText or item.label)[
    #                                prefix_len:
    #                            ],
    #                            documentation=get_completion_item_doc(item),
    #                        )
    #                        for item in sorted(
    #                            lsp_event.completion_list.items,
    #                            key=(lambda item: item.sortText or item.label),
    #                        )
    #                    ],
    #                ),
    #            )
    #            return
    #
    #        if isinstance(lsp_event, lsp.Definition):
    #            assert lsp_event.message_id is not None  # TODO: fix in sansio-lsp-client
    #            requesting_tab = self._jump2def_requests.pop(lsp_event.message_id)
    #
    #            if requesting_tab in get_tab_manager().tabs():
    #                requesting_tab.event_generate(
    #                    "<<JumpToDefinitionResponse>>",
    #                    data=jump_to_definition.Response(
    #                        [
    #                            jump_to_definition.LocationRange(
    #                                file_path=str(path),
    #                                start=_position_lsp2tk(range.start),
    #                                end=_position_lsp2tk(range.end),
    #                            )
    #                            for path, range in _get_jump_paths_and_ranges(lsp_event.result)
    #                        ]
    #                    ),
    #                )
    #            else:
    #                self.log.debug("not jumping to definition, tab was closed")
    #            return
    #
    #        if isinstance(lsp_event, lsp.Hover):
    #            assert lsp_event.message_id is not None  # TODO: fix in sansio-lsp-client
    #            requesting_tab, location = self._hover_requests.pop(lsp_event.message_id)
    #
    #            if requesting_tab in get_tab_manager().tabs():
    #                requesting_tab.textwidget.event_generate(
    #                    "<<HoverResponse>>",
    #                    data=hover.Response(location, _get_hover_string(lsp_event.contents)),
    #                )
    #            else:
    #                self.log.debug("not showing hover, tab was closed")
    #            return

    def open_tab(self, tab: tabs.FileTab) -> None:
        assert tab not in self.tabs_opened
        assert tab.path is not None
        self.tabs_opened[tab] = tab.path
        self.log.debug("tab opened")
        if self._initialized:
            self._send_tab_opened_message(tab)

    def forget_tab(self, tab: tabs.FileTab, *, may_shutdown: bool = True) -> None:
        old_path = self.tabs_opened.pop(tab)
        self.log.debug("tab closed")

        if may_shutdown and not self.tabs_opened and self._shutdown_request_id is None:
            self.log.info("no more open tabs, shutting down")
            self._shutdown_request_id = next(self._counter)
            self.write({"jsonrpc": "2.0", "id": self._shutdown_request_id, "method": "shutdown"})
        else:
            self.write(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didClose",
                    "params": {"textDocument": {"uri": old_path.as_uri()}},
                }
            )

    def request_completions(self, tab: tabs.FileTab, event: utils.EventWithData) -> None:
        if not self.is_active():
            return

        # TODO: make this work again

    #        assert tab.path is not None
    #        request = event.data_class(autocomplete.Request)
    #        lsp_id = self._lsp_client.completion(
    #            text_document_position=lsp.TextDocumentPosition(
    #                textDocument=lsp.TextDocumentIdentifier(uri=tab.path.as_uri()),
    #                position=_position_tk2lsp(request.cursor_pos),
    #            ),
    #            context=lsp.CompletionContext(
    #                # FIXME: this isn't always the case, porcupine can also trigger
    #                #        it automagically
    #                triggerKind=lsp.CompletionTriggerKind.INVOKED
    #            ),
    #        )
    #
    #        assert lsp_id not in self._autocompletion_requests
    #        self._autocompletion_requests[lsp_id] = (tab, request)

    def request_jump_to_definition(self, tab: tabs.FileTab) -> None:
        self.log.info(f"Jump to definition requested: {tab.path}")

        if not self.is_active():
            return

        # TODO: make this work again

    #        if tab.path is not None and self._lsp_client.state == lsp.ClientState.NORMAL:
    #            request_id = self._lsp_client.definition(
    #                lsp.TextDocumentPosition(
    #                    textDocument=lsp.TextDocumentIdentifier(uri=tab.path.as_uri()),
    #                    position=_position_tk2lsp(tab.textwidget.index("insert")),
    #                )
    #            )
    #            self._jump2def_requests[request_id] = tab

    def request_hover(self, tab: tabs.FileTab, location: str) -> None:
        # TODO: make this work again
        if not self.is_active():
            return

    #        if tab.path is not None and self._lsp_client.state == lsp.ClientState.NORMAL:
    #            request_id = self._lsp_client.hover(
    #                lsp.TextDocumentPosition(
    #                    textDocument=lsp.TextDocumentIdentifier(uri=tab.path.as_uri()),
    #                    position=_position_tk2lsp(location),
    #                )
    #            )
    #            self._hover_requests[request_id] = (tab, location)

    def send_change_events(self, tab: tabs.FileTab, changes: textutils.Changes) -> None:
        # No need to worry about missing changes. If the langserver hasn't started
        # yet, it will receive the actual content of the file once it starts.
        if not self.is_active():
            return

        assert tab.path is not None
        self.write(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {
                    "textDocument": {"uri": tab.path.as_uri(), "version": next(self._counter)},
                    "contentChanges": [
                        {
                            "range": {
                                "start": _position_tk2lsp(change.start),
                                "end": _position_tk2lsp(change.old_end),
                            },
                            "text": change.new_text,
                        }
                        for change in changes.change_list
                    ],
                },
            }
        )


# String in key is the command. Each project can have multiple langservers with
# different commands, e.g. if the project has both Python files and JavaScript files.
langservers: dict[tuple[Path, tuple[str, ...]], LangServer] = {}


def start_langserver(key: tuple[Path, tuple[str, ...]]) -> LangServer:
    project_root, command = key
    global_log.info(f"Running command: {command}")

    # Having to cast here is unfortunate. Basically, type checkers assume that
    # **kwargs may contain something that make it produce string.
    process = cast(
        "subprocess.Popen[bytes]",
        subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,  # log messages
            **utils.subprocess_kwargs,
        ),
    )

    log = logging.LoggerAdapter(global_log, {})
    log.process = lambda msg, kwargs: (f"(PID={process.pid}) {msg}", kwargs)
    log.info(f"Langserver process started with command '{command}', project root '{project_root}'")

    langserver = LangServer(process, log, project_root)
    langservers[key] = langserver
    return langserver


def get_or_start_langserver(tab: tabs.FileTab) -> LangServer | None:
    if tab.path is None:
        return None

    config = tab.settings.get("langserver", Optional[LangServerConfig])
    if config is None:
        return None
    assert isinstance(config, LangServerConfig)

    project_root = utils.find_project_root(tab.path)
    command = tuple(
        utils.format_command(config.command, {"porcupine_python": utils.python_executable})
    )
    key = (project_root, command)

    if key in langservers and langservers[key].is_active():
        return langservers[key]

    try:
        return start_langserver(key)
    except (OSError, subprocess.CalledProcessError):
        global_log.exception(f"failed to start langserver with command {command!r}")
        return None


# Switch the tab to another langserver, starting one if needed
def switch_langservers(
    tab: tabs.FileTab, called_because_path_changed: bool, junk: object = None
) -> None:
    old = next(
        (langserver for langserver in langservers.values() if tab in langserver.tabs_opened), None
    )
    new = get_or_start_langserver(tab)

    if old is not None and new is not None and old is new and called_because_path_changed:
        old.log.info("Path changed, closing and reopening the tab")
        old.forget_tab(tab, may_shutdown=False)
        new.open_tab(tab)

    if old is not new:
        global_log.info(f"Switching langservers: {old} --> {new}")
        tab.event_generate(
            "<<SetUnderlines>>", data=underlines.Underlines(id="diagnostics", underline_list=[])
        )

        if old is not None:
            old.forget_tab(tab)
        if new is not None:
            new.open_tab(tab)


def on_new_filetab(tab: tabs.FileTab) -> None:
    tab.settings.add_option("langserver", None, Optional[LangServerConfig])

    # TODO: some better way to pass events to the correct langsever?
    def request_completions(event: utils.EventWithData) -> str | None:
        for langserver in langservers.values():
            if tab in langserver.tabs_opened:
                langserver.request_completions(tab, event)
                return "break"
        return None

    def content_changed(event: utils.EventWithData) -> None:
        for langserver in langservers.values():
            if tab in langserver.tabs_opened:
                langserver.send_change_events(tab, event.data_class(textutils.Changes))

    def request_jump2def(event: object) -> str:
        for langserver in langservers.values():
            if tab in langserver.tabs_opened:
                langserver.request_jump_to_definition(tab)
        return "break"  # Do not insert newline

    def request_hover(event: utils.EventWithData) -> str | None:
        for langserver in langservers.values():
            if tab in langserver.tabs_opened:
                langserver.request_hover(tab, location=event.data_string)
                return "break"
        return None

    def on_destroy(event: object) -> None:
        for langserver in langservers.values():
            if tab in langserver.tabs_opened:
                langserver.forget_tab(tab)

    utils.bind_with_data(tab.textwidget, "<<ContentChanged>>", content_changed, add=True)
    utils.bind_with_data(tab.textwidget, "<<JumpToDefinitionRequest>>", request_jump2def, add=True)
    utils.bind_with_data(tab.textwidget, "<<HoverRequest>>", request_hover, add=True)
    # utils.bind_with_data(tab, "<<AutoCompletionRequest>>", request_completions, add=True)
    tab.bind("<Destroy>", on_destroy, add=True)

    tab.bind("<<TabSettingChanged:langserver>>", partial(switch_langservers, tab, False), add=True)
    tab.bind("<<PathChanged>>", partial(switch_langservers, tab, True), add=True)
    switch_langservers(tab, called_because_path_changed=False)


# And now, some UI to control the madness...


class LangserversTab(tabs.Tab):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.title_choices = ["Langservers"]

        self._vsplit = utils.PanedWindow(self, orient="vertical")
        self._vsplit.pack(fill="both", expand=True)

        self._treeview = ttk.Treeview(
            self._vsplit,
            columns=("command", "project", "status"),
            show="headings",
            selectmode="browse",
        )
        self._treeview.bind("<<TreeviewSelect>>", self._select_langserver)
        self._vsplit.add(self._treeview, stretch="always")

        self._treeview.column("status", width=100, stretch=False)

        self._treeview.heading("command", text="Command")
        self._treeview.heading("project", text="Project")
        self._treeview.heading("status", text="Status")

        self._text: tkinter.Text | None = None
        self._last_text: str | None = None

        self._item_id_to_langservers_key: dict[str, tuple[Path, tuple[str, ...]]] = {}

        self._refresh_ui()

    def _refresh_ui(self) -> None:
        # TODO: use a tighter timeout? maybe same as the main thing?
        # just must make sure we don't eat too much cpu power
        self.after(300, self._refresh_ui)

        for key, langserver in langservers.items():
            if key not in self._item_id_to_langservers_key.values():
                item_id = self._treeview.insert("", "end")
                assert item_id not in self._item_id_to_langservers_key.keys()
                self._item_id_to_langservers_key[item_id] = key

        for item_id, key in list(self._item_id_to_langservers_key.items()):
            if key in langservers:
                self._treeview.item(
                    item_id,
                    values=(
                        " ".join(map(utils.quote, key[1])),
                        str(key[0]),
                        langservers[key].get_status_string(),
                    ),
                )
            else:
                self._treeview.delete(item_id)
                del self._item_id_to_langservers_key[item_id]

        assert sorted(langservers.keys()) == sorted(self._item_id_to_langservers_key.values())

        if self._text is not None:
            item_ids = self._treeview.selection()
            if item_ids:
                new_text = "\n".join(
                    langservers[self._item_id_to_langservers_key[item_ids[0]]].stderr_lines
                )
            else:
                new_text = ""

            if self._last_text != new_text:
                self._text.config(state="normal")
                self._text.delete("1.0", "end")
                self._text.insert("end", new_text)
                self._text.see("end")
                self._text.config(state="disabled")

    def _select_langserver(self, junk: object) -> None:
        if self._text is None:
            bottom_frame = ttk.Frame(self._vsplit)
            self._vsplit.add(bottom_frame, height=100)

            bottom_frame.grid_rowconfigure(4, weight=1)
            bottom_frame.grid_columnconfigure(0, weight=1)

            stderr_frame = ttk.LabelFrame(bottom_frame, text="Langserver's stderr")
            stderr_frame.grid(row=0, column=0, rowspan=5, sticky="nswe")

            # ttk.Label(bottom_frame, text="Langserver's stderr:").grid(row=0, column=0, sticky="w")

            self._text = textutils.create_passive_text_widget(
                stderr_frame, is_focusable=True, width=1, height=1, font="TkFixedFont"
            )
            self._text.pack(fill="both", expand=True, padx=5, pady=5)
            self._text.config(state="normal")

            # TODO
            ttk.Button(bottom_frame, text="Restart", command=self._restart).grid(
                row=0, column=1, padx=5, pady=10
            )

        self._refresh_ui()

    def _restart(self) -> None:
        item_ids = self._treeview.selection()
        if not item_ids:
            return

        key = self._item_id_to_langservers_key[item_ids[0]]
        if key in langservers:
            langserver = langservers.pop(key)
            tabs_opened = list(langserver.tabs_opened)
            try:
                langserver.process.kill()
            except OSError:
                pass
        else:
            tabs_opened = []

        try:
            langserver = start_langserver(key)
        except (OSError, subprocess.CalledProcessError) as e:
            messagebox.showerror(
                "Error", "Langserver failed to start.", detail=f"{type(e).__name__}: {str(e)}"
            )
            return None
        else:
            for tab in tabs_opened:
                langserver.open_tab(tab)

    def on_focus(self) -> None:
        self._treeview.focus_set()


def show_langservers() -> None:
    for tab in get_tab_manager().tabs():
        if isinstance(tab, LangserversTab):
            get_tab_manager().select(tab)
            return
    get_tab_manager().add_tab(LangserversTab(get_tab_manager()))


# Name includes langserver because in my experience, it sometimes shows up in
# tk error messages without the full Python name.
def _langserver_timer_callback() -> None:
    for langserver in langservers.values():
        langserver.receive_data_and_handle_it()

    get_tab_manager().after(50, _langserver_timer_callback)


def setup() -> None:
    get_tab_manager().add_filetab_callback(on_new_filetab)
    _langserver_timer_callback()

    menubar.get_menu("Langservers").add_command(
        label="Show running langservers", command=show_langservers
    )
