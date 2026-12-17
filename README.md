# BrainMonkey

A terminal chat for locally installed Ollama models, with persistent sessions,
web page reading, local file access and optional isolated plugins. It requires
Python 3, an interactive terminal and Ollama with the selected model. Plugins
also require Bubblewrap and Linux user namespaces.

## Installation

This repository contains source code, not prebuilt plugin packages. On Linux,
install Python 3, Git, Ollama and Bubblewrap using your distribution's
instructions, start Ollama and install a model. Then:

```sh
git clone --recurse-submodules https://github.com/aescuderos/brainmonkey.git
cd brainmonkey
ollama pull qwen3:8b
python3 brainmonkey.py
```

For an existing clone, run `git submodule update --init --recursive` to obtain
the plugin sources. The core works without plugins. For example, build the
network-search and word-count plugins (no extra Python dependencies):

```sh
python3 package_plugins.py web_search
python3 package_plugins.py word_count
```

Restart BrainMonkey and enable newly built plugins in **Tools**. Rebuilt
packages have their own identity and are disabled until explicitly enabled.
The [plugin repositories](#plugin-repositories) describe prerequisites,
installation, capabilities and limitations for each plugin. Native packages
are platform-specific; build them for the target system.

## Interface

`python3 qwen_cli.py` also works. Compatible terminals show BrainMonkey in the
window title. The tabs and footer stay visible. A new session is created on
startup with a short unique code; previous sessions remain saved. The code is
replaced by the first request as the automatic title, unless the session was
renamed. The current session title is right-aligned in the header. The welcome
card appears in an empty session and disappears once it has content. A compact
version is used when the terminal is too small to show the full card and chat.

`Tab` cycles through **Current**, **Sessions**, **Permissions** and
**Tools** and **Model**; `Shift+Tab` goes backwards. In **Sessions**,
use the arrow keys and `Enter` to open a session. Press `d` or Delete and
confirm with `y` to delete the selected session, its history, archived context
and session permissions. Permanent permissions are retained. The active
session can also be deleted; another session is selected or created in its
place. A session cannot be deleted while processing.

In **Permissions**, select a saved permission and press `r` or Delete, then
confirm with `y` to revoke that entry. Session and permanent permissions for
the same domain are separate entries. Press `n` or Escape to cancel either
confirmation. `Ctrl+G` toggles BrainMonkey mouse mode for tabs, the lists,
thoughts and the scroll wheel. Mouse mode is on at startup; use Shift while
selecting text to access the terminal's native selection (if supported by the
terminal), or turn mouse mode off with `Ctrl+G`.

In **Tools**, select web search, page reading, the research subagent, **Ask user**,
**Read local files**, **Create Markdown files**, **Read ebooks**, **PDF tools**
or **Read responses aloud** and
press `Enter` or `Space` to toggle it. With mouse mode enabled, clicking a
tool also toggles it. Built-in tools are enabled by default. Newly built or
changed plugins must be enabled explicitly. Settings are global and
persist across restarts. Changes apply to new requests, not requests already
running. Disabling page reading also disables automatic reading of search
results. Subagents share the same enabled-tool settings.

When **Read responses aloud** is enabled, completed responses are spoken
locally; other people nearby may hear them. Spanish and English use Piper
neural voices and `paplay` (PulseAudio/PipeWire). Other detected languages use
the packaged eSpeak NG engine where a suitable voice exists; this fallback is
reported in the chat. No external synthesis engine or voice is needed, but
`paplay` and a working audio server are required for playback. Playback is
queued without blocking the interface. The
setting applies to new requests, including in noninteractive mode. Language
detection is approximate; very short or uncertain text uses the system language.
Responses over 12,000 characters are not spoken, and speech errors are shown.

The speech package includes both voices when built. To build it from source, install
the dependencies from `requirements.txt` into `.deps`, then obtain the voices:

```sh
python3 -m pip install --target .deps -r requirements.txt
PYTHONPATH=.deps python3 -m piper_tts.download_voices --download-dir .voices es_ES-davefx-medium en_GB-alba-medium
```

Piper is [GPL-3.0](https://github.com/OHF-Voice/piper1-gpl). The Spanish
[davefx voice](https://huggingface.co/rhasspy/piper-voices/tree/main/es/es_ES/davefx/medium)
uses CC0 data. The English [alba voice](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_GB/alba/medium)
uses the [Alba speech corpus](https://doi.org/10.7488/ds/2506) by Cassia
Valentini-Botinhao and Junichi Yamagishi (University of Edinburgh, 2019),
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

**Ask user** lets the model request missing requirements or preferences and wait
for your reply before continuing. Type your answer and press `Enter`, or press
`Esc` to skip. You can paste text, switch tabs or use other sessions while a
question waits. Existing unsent text is restored after answering. Questions and
replies are saved in the conversation. Replies beginning with `/` are treated
as text, not commands. Subagents can ask too, with a shared limit of three
questions per request and 4,000 characters per reply. This tool is enabled by
default and can be disabled. In noninteractive mode, an empty reply skips.

In **Model**, use the arrow keys and `Enter` or `Space` to choose from the
models installed in the local Ollama instance; clicking also selects when mouse
mode is enabled. The list is refreshed when opening the tab; press `r` to refresh
it again. If Ollama is unavailable or no models are installed, the tab reports
the problem. The previously selected model is retained until you choose another;
if it is no longer installed, select an available one. The selection
is global and persistent, including for noninteractive mode. The default remains
8B until changed. New requests, their subagents and context compaction use the
selected model; requests already running keep their original model. The welcome
card shows the selected model. For example, install models locally with
`ollama pull qwen3:8b`, `ollama pull qwen3:14b` or `ollama pull qwen3:32b`.
Selecting a model does not modify other applications' choices.
Different models vary in tool-calling and thinking support; installing a model
does not guarantee that it supports every BrainMonkey feature.
Larger models need more memory and may run more slowly, especially if other
applications are using Ollama at the same time. 32B may exceed available memory.

Type `/` for command suggestions. Use the arrow keys to select and `Tab` to
complete; the input line shows the remaining command and expected arguments,
such as `/rename <name>`, without inserting them. `Tab` switches tabs when
there are no suggestions. Session names can be up to 200 characters long.

- `/help`: show help.
- `/new`: create a session without deleting existing ones.
- `/rename <name>`: rename the current session.
- `/permissions`: open the permissions tab.
- `/revoke <domain>`: revoke the domain's session and permanent permissions.
- `/quit` or `quit`: exit; saved sessions remain available.

The previous Spanish command names are still accepted for compatibility.
In the input, use up/down to recall entries and commands from the current
session; the unsent draft and its cursor are restored when returning to the
end. Command suggestions take priority when typing `/`. Input history is saved
with the session and deleted with it. For older sessions, previous user
messages are recovered from the transcript, including clarification replies;
commands from before this feature cannot be recovered. Use Page Up/Page Down or
the wheel to scroll through the chat. You can switch
sessions while another is processing; the session list marks it as working.

The dark theme can be disabled with `NO_COLOR=1`. The welcome card includes a
link to the author; compatible terminals usually open the link with `Ctrl+click`.
If a response is interrupted, the request remains visible but must
be sent again. Model-generated thoughts can contain mistakes or be in another
language. Each thought is collapsed before its response: click it to expand
or collapse it. With the keyboard, use `Ctrl+T` to select and cycle through
thoughts, `Enter` to expand or collapse, and `Esc` to return to the input.

With BrainMonkey mouse mode on, hold Shift while selecting text, or turn the
mouse mode off with `Ctrl+G`. Use `Ctrl+Shift+C` to copy or `Ctrl+Shift+V` to
paste. Right-click behavior depends on the terminal and may open a menu instead
of copying or pasting directly. In terminals supporting
bracketed paste, line breaks become spaces and pasted text remains in the input
without being sent. Pasting cannot answer a permission prompt.

The model receives the computer's local date and time for each request; their
accuracy depends on the system clock and time zone. The model is instructed to
answer in the user's language, speak casually and refer to itself as “we”.
Model compliance can vary.

## Internet access

Before querying DuckDuckGo or reading a page without saved permission, the
interface displays the domain and request. Choose:

- `1`: allow once.
- `2`: allow for the session, including after a restart.
- `3`: allow permanently for all sessions.
- `n` or Escape: deny.

Permissions apply to the exact domain; subdomains require separate permission.
Saved DuckDuckGo permission allows later queries to be sent without another
prompt. Page-reader redirects to another domain require separate permission;
the plugin's raw HTTP requests do not follow redirects. Local,
private and reserved URLs remain blocked even when permission is granted.

Search attempts to read the first two results automatically, subject to the
same permissions. If a site returns HTTP 403, BrainMonkey avoids retrying that
domain during the request and tries later search results instead. A 403 means
the site refused access; it cannot necessarily be resolved by the application.
If a page cannot be read, the model receives the error along with the search
snippets. A request can search up to four times and read up to
eight pages, including subagent requests. BrainMonkey reads HTML and plain text,
does not execute JavaScript and does not open PDFs. Reads are limited to 4 MB
per page and 6,000 characters are sent to the model. Truncation is indicated.
Some sites block access or require JavaScript; DuckDuckGo can request
verification or change its format. Check sources and responses.

For complex requests, BrainMonkey may delegate research to up to two local subagents.
They run sequentially using the same model, share the session's permissions and
web limits, and cannot create further subagents. Their activity appears in the
chat. Delegation can increase response time and resource usage.

Sessions, conversations, thoughts and permissions are stored locally in
`~/.local/state/qwen-cli/sessions.sqlite3` (or `$XDG_STATE_HOME/qwen-cli`).
The database is unencrypted and created with private permissions. As context
grows, earlier messages are automatically summarized before being sent to the
model. The visible conversation and original compacted messages remain in the
database. Summaries can omit details, and the limit is estimated from size
rather than exact token counts. If a single request is too large or compaction
fails, an error is shown without deleting history.

## Local files, ebooks and PDFs

The local file reader reads UTF-8 text only, up to 20 MB, in chunks of 6,000
characters. Every read requires approval for the resolved, absolute file path;
permission cannot be saved. PDF tools independently require approval for every
input file. A PDF operation that creates a file requires a separate, one-time
confirmation showing the destination and operation. It always creates a new
`.pdf` file and refuses to overwrite an existing file, including the original.
Subagents follow the same rules. Each tool can be disabled in **Tools**.

**Create Markdown files** writes a new UTF-8 `.md` file only after one-time
confirmation of the absolute destination and full content. It refuses to
overwrite files and limits the content to 10,000 characters.

**Read ebooks** reads unencrypted EPUB, FB2, MOBI and AZW3 books, returning
up to 6,000 characters at a time with an offset for the next chunk. Each read
requires approval for the resolved path; it does not modify the book. PDF books
use **PDF tools** instead. The book must be at most 20 MB, and expanded
contents are limited to 60 MB. Image-only pages cannot be read as text; use
PDF OCR where appropriate. Books with DRM or unsupported structures are
reported as errors. Parsing and Kindle extraction run locally in a
network-isolated Bubblewrap (`bwrap`) process with temporary storage in memory,
resource limits and a 45-second execution timeout; Bubblewrap and Linux user namespaces
must be available. The [mobi](https://github.com/iscc/mobi) Kindle extractor
is GPL-3.0-only. Markdown creation and ebook reading can be disabled
independently in **Tools**.

## Isolated plugins

BrainMonkey discovers optional plugins in `plugins/` at startup. A plugin can
be a directory or a ZIP archive with the `.brainmonkeyplugin` extension;
`plugin.json` and `main.py` must be at its root. Package contents are checked
for unsafe paths, symlinks, duplicate entries and size limits, then captured
and identified as a whole. Restart BrainMonkey after adding, changing or
removing a plugin. The supported archive names are
`word_count.brainmonkeyplugin`, `web_search.brainmonkeyplugin`,
`ebook.brainmonkeyplugin`, `pdf.brainmonkeyplugin` and
`speech.brainmonkeyplugin`. Their source repositories are checked out in
`plugin_sources/` as Git submodules.
Third-party plugins must be enabled explicitly in **Tools**;
its listed capabilities and enabled state are saved across restarts. A plugin
whose manifest, code or declared resources change is disabled until explicitly re-enabled. A broken
manifest prevents startup and reports which plugin needs fixing.

Plugins run locally in a separate Bubblewrap process with no direct network,
home directory or host filesystem access apart from read-only system runtime
files under `/usr`, `/lib` and `/lib64`. Isolation requires Linux user
namespaces and `bwrap`; there is no unrestricted fallback. This reduces risk
but is not a guarantee against sandbox vulnerabilities. Do not install
untrusted plugins. The sandbox does not permit child processes. Directory
plugins have a 16 MB temporary filesystem, 512 MB address space and 30 seconds
of CPU. Packages have a 700 MB temporary filesystem, 1 GB address space and
60 seconds of CPU; the speech hook has 300 seconds of CPU. The normal plugin
time limit is 45 seconds and the speech limit is 600 seconds, excluding time
spent in brokered operations. Each declared worker has its own sandbox and
limits.

A version 1 tool `plugin.json` has a unique `name`, display `label`,
`capabilities` array and Ollama-compatible `definition` whose `name` matches
the plugin. The optional `kind: "speech"` hook has the reserved name `hablar`,
no model tool definition and is invoked after a response only when enabled.
Capabilities can be existing built-in model tools or generic broker services,
not other plugins or the research subagent. `http_get` fetches a bounded public
URL without following redirects, after domain authorization; `try_read_page`
uses the built-in page reader. `read_binary` and `binary_chunk` provide approved
file snapshots; `create_binary`, `write_chunk` and `finish_binary` create only
an approved new destination specified in the original arguments. `run_isolated`
executes only workers declared and included in that package. The speech hook
uses `audio_start`, `audio_chunk` and `audio_finish` to send bounded raw PCM to
one playback process; it cannot access the audio server directly.
A plugin cannot call a disabled built-in.
Requests use the same permission prompts, limits and saved domain permissions
as direct tool calls. Previously saved domain permissions therefore also apply
to plugin requests; revoke them in **Permissions** if necessary.

The program uses UTF-8 JSON lines on stdin and stdout. It receives
`{"arguments": {...}}`. To request a declared capability, write
`{"call": "leer_archivo", "arguments": {"ruta": "/absolute/path"}}`
and flush stdout; read one `{"response": "..."}` line before sending another
request. Responses contain the existing tool's JSON-encoded text. The plugin
finishes with `{"result": ...}` or `{"error": "..."}`. Other stdout output,
undeclared capabilities, overlapping requests, messages over 100 KB and more
than eight capability calls for directory plugins or 128 non-chunk calls for
packages are rejected; binary and audio chunks have a separate limit of 4,096.
stderr is reserved for diagnostics. Plugins can use the Python standard
library but cannot access the project's `.deps` or arbitrary local modules.
A package can include Python modules under `deps/` and other files at safe
relative paths; these are unpacked inside its sandbox and included in its
identity. The optional `resources` array also supports bounded individual
files.

Web search, ebook reading, PDF tools and speech are optional isolated plugins.
Page reading, the research subagent, user questions, local file reading and
Markdown creation remain part of the application.

## Plugin repositories

- [Web search](https://github.com/aescuderos/brainmonkey-plugin-web-search)
- [Ebooks](https://github.com/aescuderos/brainmonkey-plugin-ebook)
- [PDF and OCR](https://github.com/aescuderos/brainmonkey-plugin-pdf)
- [Speech](https://github.com/aescuderos/brainmonkey-plugin-speech)
- [Word count example](https://github.com/aescuderos/brainmonkey-plugin-word-count)

To build a package with dependencies, install `requirements.txt` into `.deps`, obtain the
appropriate voices and OCR build inputs, then run e.g.
`python3 package_plugins.py speech --replace`. Supported names are
`web_search`, `word_count`, `ebook`, `pdf` and `speech`. The PDF builder also
requires the local `.ocr-runtime` tree, system Poppler, DejaVu Sans and Debian
package metadata to collect native libraries and notices. Existing packages
are not replaced without `--replace`. These packages include native Linux
components built for the current x86-64/Python environment; rebuilding or
appropriate platform-specific packages may be necessary elsewhere. Rebuilt
packages with different archive bytes, including ZIP metadata, must be
explicitly re-enabled.

PDF tools can read text, metadata and form field names; create a PDF from text;
combine, extract and reorder pages; add text at the top of a page; and fill
existing text-based form fields. OCR extracts text from scanned pages in Spanish
or English; it does not add a searchable layer to the PDF. PDF results are
bounded: up to 10 pages per text request, three per OCR request, 4,500
characters of page text and 10 form field names per response (truncation is
indicated; field listing supports an offset). Each input is limited to 20 MB;
combined inputs and generated PDFs are limited to 60 MB. Encrypted PDFs, digital signatures, editing
existing text in place, and arbitrary PDF editing are not supported. Local
files and PDFs are untrusted data; approved contents can appear in the model's
conversation history and may be sent to a web service if a subsequent web
request is authorized.

The PDF package contains `pdftoppm`, Tesseract, Spanish and English OCR data,
its Python libraries and native dependencies. PDF parsing, rendering and OCR
run in network-isolated Bubblewrap processes; generic brokers handle approved
inputs, isolated workers and new-file creation.

Ollama streams its response, so the former 120-second limit no longer applies
to the entire response while generation continues. Idle and total time limits
still apply. Only one interface instance can use a session store at a time.
If generation reaches its limit, BrainMonkey retries once without model
thinking. Compaction retries with a larger generation limit; incomplete
responses and summaries are not treated as complete.
The application does not offer a general command-execution tool.

Without an interactive terminal, the legacy chat mode has no sessions or
compaction and asks for one-time web permission. It loads the saved tool
settings at startup. Its commands are `/help`, `/thought`, `/new` and `/quit`.

The full test suite expects the original packaged plugins, including specific
package identities. Those packages are not published in these source
repositories, and locally rebuilt archives may have different identities.
To run the full suite in an environment containing the original packages:

```sh
python3 -m unittest -v
```

For a clean source checkout, a focused packaging smoke test needs no plugin
archives or extra Python dependencies:

```sh
python3 -m unittest -q test_plugins.PluginTests.test_build_omits_git_metadata_from_plugin_source
```
